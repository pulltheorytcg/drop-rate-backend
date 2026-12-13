"""Plan 30 part 2: permanent card and set pages with UK prices (Shopify metaobject pages).

Owner, 13 Dec 2026: "start the card and set pages … we want an automated system".

One page per card printing (``/pages/card/<handle>``) and per set (``/pages/set/<handle>``),
filled from our own data, no paid calls per run:

* **Which cards:** every printing in the sets we stock (live Shopify listings linked to a
  reference printing). First batch: One Piece, English and Japanese. Japanese Pokémon waits
  for an English name source (our library holds Japanese names only).
* **One page per printing:** One Piece printings come from two sources (Punk Records and
  Bandai Official) with the same ids; Punk Records is kept, Bandai Official only fills gaps.
* **Price:** the existing rule (``market_price``): eBay UK asking from 3+ distinct sellers,
  else Cardmarket, else no price. "Based on N UK sellers, checked <date>".
* **Google's rule on mass-made pages:** a card page is shown to search only when it carries a
  real UK price or our stock; otherwise it is kept but marked ``noindex`` (never deleted).
* **Pictures:** none (rights notes of 7 Dec; Bandai pictures carry a SAMPLE mark).
* **Writes:** ``metaobjectUpsert`` by handle (idempotent); an entry whose ``data_digest`` is
  unchanged is not written again. Never deletes, never changes prices or listings.

Switched off unless ``TCG_CARD_PAGES_ENABLED`` is on and both Shopify page types
(``card_set``, ``card``) exist; the job checks for them and does nothing otherwise.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping
from uuid import UUID, uuid4

from . import market_price
from .db import user_connection

log = logging.getLogger(__name__)

SETTING = "TCG_CARD_PAGES_ENABLED"
CARD_TYPE = "card"
SET_TYPE = "card_set"
PREFERRED_PROVIDER = "Punk Records"
FALLBACK_PROVIDER = "Bandai Official"
FIRST_BATCH = (("ONE_PIECE_CARD_GAME", "English"), ("ONE_PIECE_CARD_GAME", "Japanese"))
GAME_NAMES = {"ONE_PIECE_CARD_GAME": "One Piece Card Game"}
RELATED_CARDS = 6
TOP_CARDS = 10
MAX_SET_CARDS = 1000  # Shopify lists hold up to 1,024 references
LOOP_FIRST_DELAY_SECONDS = 15 * 60
LOOP_SECONDS = 24 * 60 * 60
WRITE_PAUSE_SECONDS = 0.25

_RARITY = {
    "common": "Common", "uncommon": "Uncommon", "rare": "Rare", "superrare": "Super Rare",
    "secretrare": "Secret Rare", "leader": "Leader", "special": "Special", "promo": "Promo",
    "treasurerare": "Treasure Rare", "sp": "Special",
}


def enabled() -> bool:
    return os.getenv(SETTING, "false").strip().lower() in {"1", "true", "yes", "on"}


def _text(value: Any) -> str:
    return " ".join(str(value or "").split())


def slug(value: Any) -> str:
    text = unicodedata.normalize("NFKD", _text(value))
    text = "".join(char for char in text if not unicodedata.combining(char))
    text = text.casefold().replace("&", " and ").replace("'", "").replace("’", "")
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")


def rarity_words(value: Any) -> str:
    key = re.sub(r"[^a-z]", "", _text(value).casefold())
    return _RARITY.get(key, _text(value))


_CODE_RE = re.compile(r"[\[【]\s*([A-Z]{1,4}\s*-?\s*\d{1,3}(?:\s*-\s*[A-Z]{1,4}\d{0,3})?)\s*[\]】]")


def set_code(name: Any) -> str:
    """"OP-09" from "BOOSTER PACK -EMPERORS IN THE NEW WORLD- [OP-09]" or "…【OP-09】"."""
    match = _CODE_RE.search(_text(name))
    return re.sub(r"\s+", "", match.group(1)).upper() if match else ""


def set_title(name: Any) -> str:
    """Readable English set title: "Emperors in the New World (OP-09)"."""
    text = _text(name)
    code = set_code(text)
    text = _CODE_RE.sub("", text).strip()
    inner = re.search(r"-\s*(.+?)\s*-\s*$", text)
    if inner:
        text = inner.group(1)
    small = {"in", "the", "of", "and", "a", "to", "on", "for", "at"}
    words = text.lower().split()
    if text.isupper() or text.islower():
        text = " ".join(w if (i and w in small) else w[:1].upper() + w[1:] for i, w in enumerate(words))
    return f"{text} ({code})" if code else text


def printing_label(provider_id: Any) -> str:
    """"Parallel 2" for an ``_p2`` printing, "" for the base printing."""
    match = re.search(r"_p(\d+)$", _text(provider_id))
    return f"Parallel {match.group(1)}" if match else ""


def card_handle(card: Mapping[str, Any]) -> str:
    if card.get("handle_override"):
        return str(card["handle_override"])
    return _derived_card_handle(card["name_en"], card)


def _derived_card_handle(name: Any, card: Mapping[str, Any]) -> str:
    parts = [slug(name), slug(card["number"])]
    label = printing_label(card["provider_id"])
    if label:
        parts.append(slug(label))
    parts.append(slug(card["language"]))
    return "-".join(part for part in parts if part)[:200]


def set_handle(card_set: Mapping[str, Any]) -> str:
    return "-".join(p for p in (slug(set_title(card_set["name_en"])), slug(card_set["language"])) if p)[:200]


SEO_TITLE_MAX = 70
SUFFIX = " | Drop Rate"


def seo_title_text(main: str) -> str:
    """Fit the page title in 70 characters, cutting the main part at a word, never the suffix.

    A cut "| Drop" made the theme add its own " – Drop Rate" (seen 13 Dec).
    """
    room = SEO_TITLE_MAX - len(SUFFIX)
    main = _text(main)
    if len(main) > room:
        main = main[:room].rsplit(" ", 1)[0].rstrip(" -–|,")
        # Never end on a dangling joiner: "Card List & UK" read as broken (13 Dec).
        words = main.split()
        while len(words) > 1 and words[-1].casefold() in _DANGLING:
            words.pop()
        main = " ".join(words)
    return main + SUFFIX


_DANGLING = {"&", "and", "uk", "-", "–", "|", ",", "of", "the", "in", "for", "with"}


def money(minor: int | None) -> str:
    return "" if not minor else f"£{minor / 100:,.2f}"


def card_title(card: Mapping[str, Any]) -> str:
    label = printing_label(card["provider_id"])
    return " ".join(p for p in (card["name_en"], card["number"], label, card["language"]) if p)


def card_fields(card: Mapping[str, Any], *, set_gid: str | None, related: list[str],
                now: datetime) -> dict[str, Any]:
    """The card page's fields (strings, as Shopify takes them) plus its digest."""
    price = card.get("price") or {}
    minor = price.get("market_value_minor")
    title = card_title(card)
    set_name = set_title(card["set_name_en"])
    rarity = rarity_words(card.get("rarity"))
    basis = price.get("label") or ""
    checked = price.get("checked_at")
    checked_date = checked.date().isoformat() if isinstance(checked, datetime) else (
        str(checked)[:10] if checked else now.date().isoformat())
    stock = list(card.get("stock") or [])
    has_value = bool(minor)
    lines = [f"{card['name_en']} {card['number']} is a {rarity + ' ' if rarity else ''}card from "
             f"{set_name} in the {GAME_NAMES.get(card['system_code'], card['system_code'])}, "
             f"{card['language']} printing{', ' + printing_label(card['provider_id']).lower() if printing_label(card['provider_id']) else ''}."]
    if has_value:
        lines.append(f"UK price: {money(minor)} ({basis}, checked {checked_date}).")
    else:
        lines.append("We don't have enough UK price evidence for this card yet.")
    lines.append(f"We have {len(stock)} {'copy' if len(stock) == 1 else 'copies'} in stock." if stock
                 else "None in stock right now. Sell yours with Drop Rate.")
    description = " ".join(lines)
    fields = {
        "display_title": title,
        "name": card["name_en"],
        "number": card["number"],
        "game": GAME_NAMES.get(card["system_code"], card["system_code"]),
        "language": card["language"],
        "rarity": rarity,
        "printing": printing_label(card["provider_id"]),
        "set": set_gid or "",
        "price_gbp": f"{minor / 100:.2f}" if has_value else "",
        "price_basis": basis if has_value else "",
        "price_sellers": str(price["seller_count"]) if has_value and price.get("seller_count") else "",
        "price_checked": checked_date if has_value else "",
        "in_stock": json.dumps(stock) if stock else "",
        "related": json.dumps(related) if related else "",
        "intro": description,
        "seo_title": seo_title_text(f"{title} UK Price" + (f" {money(minor)}" if has_value else "")),
        "seo_description": description[:320],
        "noindex": "false" if (has_value or stock) else "true",
    }
    return _with_digest(fields, now)


def card_table(cards: list[Mapping[str, Any]], card_handles: Mapping[str, str]) -> list[dict[str, Any]]:
    """Every card of the set for the set page's list (a JSON field: Liquid lists stop at 50).

    ``h`` (the card page address) only for cards that have a page.
    """
    ordered = sorted(cards, key=lambda c: (_number_value(c["number"]), c["provider_id"]))
    rows = []
    for card in ordered:
        minor = (card.get("price") or {}).get("market_value_minor")
        rows.append({"t": card["name_en"] + (f" ({printing_label(card['provider_id'])})"
                                             if printing_label(card["provider_id"]) else ""),
                     "n": card["number"], "r": rarity_words(card.get("rarity")),
                     "p": round(minor / 100, 2) if minor else None,
                     "h": card_handles.get(card["key"])})
    return rows


def set_fields(card_set: Mapping[str, Any], cards: list[Mapping[str, Any]], card_gids: Mapping[str, str],
               *, now: datetime, card_handles: Mapping[str, str] | None = None) -> dict[str, Any]:
    title = set_title(card_set["name_en"])
    priced = [c for c in cards if (c.get("price") or {}).get("market_value_minor")]
    top = sorted(priced, key=lambda c: -c["price"]["market_value_minor"])[:TOP_CARDS]
    stock = list(dict.fromkeys(gid for c in cards for gid in (c.get("stock") or [])))
    ordered = [card_gids[c["key"]] for c in cards if c["key"] in card_gids][:MAX_SET_CARDS]
    language = card_set["language"]
    intro = (f"{title} is a {language} set for the {GAME_NAMES.get(card_set['system_code'], '')}. "
             f"{len(cards)} printings, {len(priced)} with a UK price"
             + (f"; the most valuable is {top[0]['name_en']} {top[0]['number']} at "
                f"{money(top[0]['price']['market_value_minor'])}." if top else ".")
             + (f" We have {len(stock)} in stock." if stock else ""))
    fields = {
        "name": title,
        "code": set_code(card_set["name_en"]),
        "game": GAME_NAMES.get(card_set["system_code"], card_set["system_code"]),
        "language": language,
        "release_date": card_set["release_date"].isoformat() if card_set.get("release_date") else "",
        "card_count": str(len(cards)),
        "priced_count": str(len(priced)),
        "intro": intro,
        "in_stock": json.dumps(stock[:250]) if stock else "",
        "cards": json.dumps(ordered) if ordered else "",
        "top_cards": json.dumps([card_gids[c["key"]] for c in top if c["key"] in card_gids]) or "",
        "seo_title": seo_title_text(f"{title} {language} Card List & UK Prices"),
        "card_table": json.dumps(card_table(cards, card_handles or {}), ensure_ascii=False),
        "seo_description": intro[:320],
        "noindex": "false" if (priced or stock) else "true",
    }
    if fields["top_cards"] == "[]":
        fields["top_cards"] = ""
    return _with_digest(fields, now)


def _with_digest(fields: dict[str, Any], now: datetime) -> dict[str, Any]:
    digest = hashlib.sha256(json.dumps(fields, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:32]
    return {**fields, "data_digest": digest, "refreshed_at": now.replace(microsecond=0).isoformat()}


def related_cards(cards: list[Mapping[str, Any]], index: int) -> list[Mapping[str, Any]]:
    """Up to 6 neighbours in the same set by number, priced ones first."""
    target = cards[index]
    others = [c for i, c in enumerate(cards) if i != index]
    others.sort(key=lambda c: (not (c.get("price") or {}).get("market_value_minor"),
                               abs(_number_value(c["number"]) - _number_value(target["number"]))))
    return others[:RELATED_CARDS]


def _number_value(number: str) -> int:
    digits = re.findall(r"\d+", _text(number))
    return int(digits[-1]) if digits else 0


# --- Loading from our own data --------------------------------------------------

STOCKED_SETS_SQL = """
select distinct rc.provider, rc.system_code, rc.language, rc.set_id
from tcg.shopify_inventory_links l
join tcg.inventory_items i on i.id = l.inventory_id
join tcg.provider_catalogue_mappings m on m.catalogue_id = i.catalogue_id
  and m.provider_entity_type = 'CARD_PRINTING' and m.match_status = 'VERIFIED'
join tcg.reference_cards rc on (rc.provider, rc.system_code, rc.language, rc.provider_id)
  = (m.source_provider, m.system_code, m.provider_language, m.provider_id)
where l.sync_state = 'PUBLISHED' and not l.test_mode
  and (rc.system_code, rc.language) in (select x->>0, x->>1 from jsonb_array_elements($1::jsonb) x)
"""

CARDS_SQL = """
select rc.provider, rc.system_code, rc.language, rc.provider_id, rc.set_id, rc.name, rc.card_number,
       rc.rarity, rs.name as set_name, rs.release_date,
       (select en.name from tcg.reference_cards en
         where en.provider = rc.provider and en.system_code = rc.system_code
           and en.language = 'English' and en.provider_id = rc.provider_id limit 1) as name_en
from tcg.reference_cards rc
join tcg.reference_sets rs using (provider, system_code, language, set_id)
where (rc.provider, rc.system_code, rc.language, rc.set_id) in (
  select x->>'provider', x->>'system_code', x->>'language', x->>'set_id' from jsonb_array_elements($1::jsonb) x)
order by rc.set_id, rc.card_number, rc.provider_id
"""

STOCK_SQL = """
select distinct m.source_provider as provider, m.system_code, m.provider_language as language, m.provider_id,
       l.shopify_product_gid as product, p.set_name as catalogue_set
from tcg.shopify_inventory_links l
join tcg.inventory_items i on i.id = l.inventory_id
join tcg.catalogue_products p on p.id = i.catalogue_id
join tcg.provider_catalogue_mappings m on m.catalogue_id = i.catalogue_id
  and m.provider_entity_type = 'CARD_PRINTING' and m.match_status = 'VERIFIED'
where l.sync_state = 'PUBLISHED' and not l.test_mode and l.sold_at is null
  and l.shopify_product_gid is not null
"""

_CATALOGUE_CODE_RE = re.compile(r"\b(PRB|OP|EB|ST)\s*-?\s*(\d{1,2})\b", re.IGNORECASE)


def _code_key(code: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", code.upper())


def stock_matches_set(catalogue_set: Any, reference_set: Any) -> bool:
    """A copy is shown as stock for a card only if its own set does not name another set code.

    13 Dec 2026: a PRB02 reprint copy was linked to the original ST16-004 printing; showing
    it as stock for the original would substitute one printing for another (CLAUDE.md §9).
    A catalogue set with no code (e.g. "Egghead Crisis") is accepted.
    """
    match = _CATALOGUE_CODE_RE.search(_text(catalogue_set))
    if not match:
        return True
    own = _code_key(match.group(1) + match.group(2).zfill(2))
    reference = _code_key(set_code(reference_set))
    return bool(reference) and reference.startswith(own)

# 13 Dec 2026: Japanese-only printings (sets not yet released in English, promos) carried their
# Japanese name into the page title, which UK searchers never type. Our own library pairs the same
# printing id in both languages; a Japanese name that always maps to one English name is used.
NAME_PAIRS_SQL = """
select jp.name as jp_name, en.name as en_name, count(*) as pairs
from tcg.reference_cards jp
join tcg.reference_cards en on en.provider = jp.provider and en.system_code = jp.system_code
  and en.provider_id = jp.provider_id and en.language = 'English'
where jp.system_code = $1 and jp.language = 'Japanese'
group by 1, 2
"""

_LATIN = re.compile(r"[A-Za-z]")

# Japanese set-name words with a fixed English form (Bandai's own English product names).
JP_SET_WORDS = [
    ("プレミアムブースター", "Premium Booster"),
    ("エクストラブースター", "Extra Booster"),
    ("ブースターパック", "Booster Pack"),
    ("スタートデッキ", "Starter Deck"),
    ("アルティメットデッキ", "Ultimate Deck"),
    ("ファミリーデッキセット", "Family Deck Set"),
    ("プロモーションカード", "Promotion Cards"),
    ("限定商品収録カード", "Limited Product Cards"),
]


def english_name_map(pairs: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """Japanese name -> English name, only where the library agrees on one English name."""
    seen: dict[str, dict[str, int]] = {}
    for row in pairs:
        jp, en = _text(row["jp_name"]), _text(row["en_name"])
        if jp and en and _LATIN.search(en):
            seen.setdefault(jp, {})
            seen[jp][en] = seen[jp].get(en, 0) + int(row.get("pairs") or 1)
    return {jp: next(iter(names)) for jp, names in seen.items() if len(names) == 1}


_JAPANESE_RUN = re.compile(r"[\u3000-\u30ff\u3400-\u9fff\uff00-\uffef]+")


def english_set_name(name: Any) -> str:
    """"Booster Pack [OP-15]" for "ブースターパック 神の島の冒険【OP-15】"; English names unchanged.

    Bandai's Japanese product words become their English form, remaining Japanese text is dropped,
    and shouted words are put in title case ("Extra Booster Egghead Crisis [EB-04]").
    """
    text = _text(name)
    if not text or not _JAPANESE_RUN.search(_CODE_RE.sub("", text)):
        return text
    code = set_code(text)
    rest = _CODE_RE.sub("", text)
    for japanese, english in JP_SET_WORDS:
        rest = rest.replace(japanese, f" {english} ")
    rest = _text(_JAPANESE_RUN.sub(" ", rest))
    if not rest:
        return text
    rest = " ".join(word.capitalize() if word.isupper() and len(word) > 1 else word for word in rest.split())
    return f"{rest} [{code}]" if code else rest


def code_key(code: str) -> str:
    """"OP14" for "OP-14" and for the combined English code "OP14-EB04"."""
    match = re.match(r"([A-Z]+)-?(\d+)", code or "")
    return f"{match.group(1)}{int(match.group(2)):02d}" if match else ""


EN_SET_NAMES_SQL = """
select rs.name from tcg.reference_sets rs
where rs.provider = $1 and rs.system_code = $2 and rs.language = 'English'
"""


def choose_printings(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """One row per (system, language, printing id): Punk Records first, Bandai Official fills gaps."""
    chosen: dict[tuple, dict[str, Any]] = {}
    for row in rows:
        key = (row["system_code"], row["language"], row["provider_id"])
        current = chosen.get(key)
        if current is None or (current["provider"] != PREFERRED_PROVIDER and row["provider"] == PREFERRED_PROVIDER):
            chosen[key] = dict(row)
    return list(chosen.values())


async def load_batch(connection: Any, *, now: datetime, scope=FIRST_BATCH) -> dict[str, Any]:
    stocked = [dict(r) for r in await connection.fetch(STOCKED_SETS_SQL, json.dumps([list(s) for s in scope]))]
    if not stocked:
        return {"sets": [], "cards": []}
    rows = [dict(r) for r in await connection.fetch(CARDS_SQL, json.dumps(stocked, default=str))]
    cards = choose_printings(rows)
    stock_rows = [dict(r) for r in await connection.fetch(STOCK_SQL)]
    en_sets: dict[str, str] = {}
    for provider in {c["provider"] for c in cards}:
        for r in await connection.fetch(EN_SET_NAMES_SQL, provider, "ONE_PIECE_CARD_GAME"):
            code = set_code(r["name"])
            if code:
                en_sets.setdefault(code, r["name"])
                en_sets.setdefault("key:" + code_key(code), r["name"])
    names: dict[str, str] = {}
    for system in sorted({c["system_code"] for c in cards if c["language"] == "Japanese"}):
        names.update(english_name_map(dict(r) for r in await connection.fetch(NAME_PAIRS_SQL, system)))
    for card in cards:
        card["key"] = "|".join((card["provider"], card["system_code"], card["language"], card["provider_id"]))
        card["number"] = _text(card["card_number"])
        card["name_en"] = _text(card.get("name_en") or card["name"])
        if not _LATIN.search(card["name_en"]) and names.get(_text(card["name"])):
            legacy = _derived_card_handle(card["name_en"], card)
            card["name_en"] = names[_text(card["name"])]
            if legacy != _derived_card_handle(card["name_en"], card):
                card["handle_legacy"] = legacy
        code = set_code(card["set_name"])
        card["set_name_en"] = en_sets.get(code, card["set_name"]) if card["language"] != "English" else card["set_name"]
        card["set_name_legacy"] = card["set_name_en"]
        if card["language"] != "English" and code and code not in en_sets and en_sets.get("key:" + code_key(code)):
            # The English release combined codes ("OP14-EB04"): its name, with the Japanese set's own code.
            card["set_name_en"] = f'{_CODE_RE.sub("", en_sets["key:" + code_key(code)]).strip()} [{code}]'
        card["set_name_en"] = english_set_name(card["set_name_en"])
        identity = (card["provider"], card["system_code"], card["language"], card["provider_id"])
        card["stock"] = list(dict.fromkeys(
            r["product"] for r in stock_rows
            if (r["provider"], r["system_code"], r["language"], r["provider_id"]) == identity
            and stock_matches_set(r.get("catalogue_set"), card["set_name"])))
    prices = await price_printings(connection, cards, now=now)
    for card in cards:
        card["price"] = prices.get(card["key"])
    sets: dict[tuple, dict[str, Any]] = {}
    for card in cards:
        key = (card["system_code"], card["language"], set_code(card["set_name"]) or card["set_id"])
        entry = sets.setdefault(key, {"system_code": card["system_code"], "language": card["language"],
                                      "name_en": card["set_name_en"], "release_date": card.get("release_date"),
                                      "name_legacy": card["set_name_legacy"], "set_id": card["set_id"],
                                      "cards": []})
        entry["cards"].append(card)
    for entry in sets.values():
        entry["handle"] = set_handle(entry)
        legacy = set_handle({"name_en": entry["name_legacy"], "language": entry["language"]})
        if legacy != entry["handle"]:
            entry["handle_legacy"] = legacy
    return {"sets": sorted(sets.values(), key=lambda s: (s["language"], str(s["set_id"]))), "cards": cards}


def keep_existing_addresses(sets: list[dict[str, Any]], cards: list[dict[str, Any]],
                            known_sets: Mapping[str, Any], known_cards: Mapping[str, Any]) -> None:
    """A page that already exists keeps its address when names improve (never a duplicate page).

    An old address shared by two sets (two code-less Japanese sets were both "japanese") goes to
    the first set only; the other gets its new address.
    """
    taken = {entry["handle"] for entry in sets}
    for entry in sets:
        legacy = entry.get("handle_legacy")
        if legacy and entry["handle"] not in known_sets and legacy in known_sets and legacy not in taken:
            entry["handle"] = legacy
            taken.add(legacy)
    for card in cards:
        legacy = card.get("handle_legacy")
        if legacy and card_handle(card) not in known_cards and legacy in known_cards:
            card["handle_override"] = legacy


async def price_printings(connection: Any, cards: list[Mapping[str, Any]], *, now: datetime) -> dict[str, dict]:
    """The existing price rule per reference printing: eBay asking 3+ sellers, else Cardmarket."""
    from .reference_asking_display import ASKING_DISPLAY_SQL, asking_estimate_view
    keys = [{"key": c["key"], "provider": c["provider"], "system_code": c["system_code"],
             "language": c["language"], "provider_id": c["provider_id"]} for c in cards]
    views: dict[str, dict] = {}
    quotes: dict[str, tuple] = {}
    for start in range(0, len(keys), 100):
        chunk = json.dumps(keys[start:start + 100])
        for record in await connection.fetch(ASKING_DISPLAY_SQL, chunk, now):
            view = asking_estimate_view(dict(record), now=now)
            if view:
                views[record["key"]] = view
        for record in await connection.fetch(market_price.QUOTES_SQL, chunk):
            key = "|".join((record["provider"], record["system_code"], record["language"], record["provider_id"]))
            raw = record["quotes"]
            quotes[key] = (json.loads(raw) if isinstance(raw, str) else raw, record["pricing_updated_at"])
    out = {}
    for card in cards:
        quoted, checked = quotes.get(card["key"], (None, None))
        # A One Piece printing is one printing: its printing guide is quoted as "Normal".
        cardmarket = market_price.cardmarket_quote(quoted, finish="Normal", language=card["language"],
                                                   checked=checked, now=now)
        decision = market_price.decide(asking=views.get(card["key"]), cardmarket_minor=cardmarket)
        if decision["source"] == market_price.CARDMARKET:
            decision["checked_at"] = checked
        out[card["key"]] = decision
    return out


# --- Writing to Shopify -----------------------------------------------------------

DEFINITIONS_QUERY = """
query DropRateCardPageTypes { metaobjectDefinitions(first: 50) { nodes { type } } }
"""

UPSERT_MUTATION = """
mutation DropRateCardPageUpsert($handle: MetaobjectHandleInput!, $metaobject: MetaobjectUpsertInput!) {
  metaobjectUpsert(handle: $handle, metaobject: $metaobject) {
    metaobject { id handle fields { key value } }
    userErrors { field message code }
  }
}
"""

EXISTING_QUERY = """
query DropRateCardPageDigest($handle: MetaobjectHandleInput!) {
  metaobjectByHandle(handle: $handle) { id field(key: "data_digest") { value } }
}
"""


class CardPagesNotReady(RuntimeError):
    pass


async def page_types_ready(client: Any) -> bool:
    data = await client.graphql(query=DEFINITIONS_QUERY)
    nodes = ((data.get("metaobjectDefinitions") or {}).get("nodes")) or []
    return {CARD_TYPE, SET_TYPE} <= {n.get("type") for n in nodes if isinstance(n, dict)}


LIST_QUERY = """
query DropRateCardPagesList($type: String!, $after: String) {
  metaobjects(type: $type, first: 250, after: $after) {
    pageInfo { hasNextPage endCursor }
    nodes { id handle field(key: "data_digest") { value } }
  }
}
"""


async def existing_pages(client: Any, kind: str) -> dict[str, tuple[str, str]]:
    """{handle: (id, digest)} for every page of a type: ~20 calls instead of one per card."""
    pages: dict[str, tuple[str, str]] = {}
    after = None
    while True:
        data = await client.graphql(query=LIST_QUERY, variables={"type": kind, "after": after})
        block = data.get("metaobjects") or {}
        for node in block.get("nodes") or []:
            pages[str(node["handle"])] = (str(node["id"]), str((node.get("field") or {}).get("value") or ""))
        info = block.get("pageInfo") or {}
        if not info.get("hasNextPage"):
            return pages
        after = info.get("endCursor")


async def upsert(client: Any, kind: str, handle: str, fields: Mapping[str, str], *,
                 create: bool = True, known: dict[str, tuple[str, str]] | None = None) -> tuple[str | None, bool]:
    """Write one page if its digest changed; returns (gid, written). Fails closed on userErrors.

    With ``create=False`` a page that does not exist yet is not made (Google's rule on
    mass-made pages: a new page needs a real price or our stock); an existing one is
    still updated, e.g. to ``noindex`` when its price evidence went away.
    """
    if known is not None:
        entry = known.get(handle)
        found = {"id": entry[0], "field": {"value": entry[1]}} if entry else None
    else:
        existing = await client.graphql(query=EXISTING_QUERY,
                                        variables={"handle": {"type": kind, "handle": handle}})
        found = existing.get("metaobjectByHandle")
    if not found and not create:
        return None, False
    if found and ((found.get("field") or {}).get("value")) == fields["data_digest"]:
        return str(found["id"]), False
    payload = {"fields": [{"key": k, "value": str(v)} for k, v in fields.items()],
               "capabilities": {"publishable": {"status": "ACTIVE"}}}
    data = await client.graphql(query=UPSERT_MUTATION,
                                variables={"handle": {"type": kind, "handle": handle}, "metaobject": payload})
    result = data.get("metaobjectUpsert") or {}
    if result.get("userErrors"):
        raise RuntimeError(f"Shopify refused {kind} {handle}: {result['userErrors'][:2]}")
    written = result.get("metaobject") or {}
    values = {f.get("key"): f.get("value") for f in written.get("fields") or []}
    if values.get("data_digest") != fields["data_digest"]:
        raise RuntimeError(f"Shopify read-back differs for {kind} {handle}")
    if known is not None:
        known[handle] = (str(written["id"]), fields["data_digest"])
    return str(written["id"]), True


PRODUCT_LINK_NAMESPACE, PRODUCT_LINK_KEY = "drop_rate", "card_page"
PRODUCT_LINK_BATCH = 25

PRODUCT_LINKS_QUERY = """
query DropRateProductCardPages($ids: [ID!]!) {
  nodes(ids: $ids) { ... on Product { id metafield(namespace: "drop_rate", key: "card_page") { value } } }
}
"""

PRODUCT_LINK_MUTATION = """
mutation DropRateProductCardPage($metafields: [MetafieldsSetInput!]!) {
  metafieldsSet(metafields: $metafields) { metafields { key value } userErrors { field message } }
}
"""


def product_links(cards: list[Mapping[str, Any]], card_gids: Mapping[str, str]) -> dict[str, str]:
    """{product gid: card page handle} for every stocked copy whose card has a page.

    The store's product page reads ``drop_rate.card_page`` (through the store hook) to link the
    copy to its card's price page. A product is linked to one page only: the first printing
    that lists it (stock is already limited to the copy's own set, see stock_matches_set).
    """
    links: dict[str, str] = {}
    for card in cards:
        if card["key"] not in card_gids:
            continue
        for gid in card.get("stock") or []:
            links.setdefault(str(gid), card_handle(card))
    return links


async def link_products(client: Any, links: Mapping[str, str], counts: dict[str, Any], *, sleep=asyncio.sleep) -> None:
    """Set ``drop_rate.card_page`` on products whose value differs. Never removes a link."""
    counts.setdefault("products_linked", 0)
    counts.setdefault("products_link_unchanged", 0)
    counts.setdefault("product_link_errors", 0)
    items = sorted(links.items())
    for start in range(0, len(items), 100):
        chunk = items[start:start + 100]
        try:
            data = await client.graphql(query=PRODUCT_LINKS_QUERY, variables={"ids": [gid for gid, _ in chunk]})
        except Exception as exc:  # noqa: BLE001 - links are optional; pages are already written
            counts["product_link_errors"] += len(chunk)
            log.warning("CARD_PAGES_PRODUCT_READ_FAILED type=%s", type(exc).__name__)
            continue
        current = {str(node["id"]): ((node.get("metafield") or {}).get("value"))
                   for node in data.get("nodes") or [] if node and node.get("id")}
        changed = [(gid, handle) for gid, handle in chunk if gid in current and current[gid] != handle]
        counts["products_link_unchanged"] += sum(1 for gid, handle in chunk if current.get(gid) == handle)
        for offset in range(0, len(changed), PRODUCT_LINK_BATCH):
            batch = changed[offset:offset + PRODUCT_LINK_BATCH]
            try:
                result = (await client.graphql(query=PRODUCT_LINK_MUTATION, variables={"metafields": [
                    {"ownerId": gid, "namespace": PRODUCT_LINK_NAMESPACE, "key": PRODUCT_LINK_KEY,
                     "type": "single_line_text_field", "value": handle} for gid, handle in batch]})
                          ).get("metafieldsSet") or {}
                if result.get("userErrors"):
                    raise RuntimeError("metafieldsSet refused")
                written = sorted(str(m.get("value")) for m in result.get("metafields") or [])
                if written != sorted(handle for _, handle in batch):
                    raise RuntimeError("metafieldsSet read-back differs")
                counts["products_linked"] += len(batch)
            except Exception as exc:  # noqa: BLE001 - one bad batch never stops the pass
                counts["product_link_errors"] += len(batch)
                log.warning("CARD_PAGES_PRODUCT_LINK_FAILED type=%s", type(exc).__name__)
            await sleep(WRITE_PAUSE_SECONDS)


async def run_pass(pool: Any, client: Any, actor_user_id: UUID, *, apply: bool, limit: int | None = None,
                   now: datetime | None = None, sleep=asyncio.sleep) -> dict[str, Any]:
    """Build every page of the batch; with ``apply`` write the changed ones. Never deletes."""
    now = now or datetime.now(timezone.utc)
    async with user_connection(pool, actor_user_id, f"card-pages:{uuid4()}", readonly_snapshot=True) as connection:
        batch = await load_batch(connection, now=now)
    sets, cards = batch["sets"], batch["cards"]
    counts = {"sets": len(sets), "cards": len(cards),
              "cards_priced": sum(1 for c in cards if (c.get("price") or {}).get("market_value_minor")),
              "cards_in_stock": sum(1 for c in cards if c.get("stock")),
              "written": 0, "unchanged": 0, "errors": 0}
    counts["cards_indexable"] = sum(1 for c in cards if (c.get("price") or {}).get("market_value_minor") or c.get("stock"))
    if not apply:
        sample = [{"handle": card_handle(c), "title": card_title(c),
                   "price": money((c.get("price") or {}).get("market_value_minor")),
                   "basis": (c.get("price") or {}).get("label")} for c in cards[:10]]
        return {"mode": "DRY_RUN", "counts": counts, "sample": sample,
                "sets": [{"handle": s["handle"], "cards": len(s["cards"])} for s in sets]}
    if not await page_types_ready(client):
        raise CardPagesNotReady("The Shopify page types card and card_set do not exist yet")
    budget = limit if limit is not None else 10 ** 9
    known_sets = await existing_pages(client, SET_TYPE)
    known_cards = await existing_pages(client, CARD_TYPE)
    keep_existing_addresses(sets, cards, known_sets, known_cards)
    set_gids: dict[str, str] = {}
    for entry in sets:  # first pass: make missing set pages (no card lists yet) so cards can point at them
        if entry["handle"] in known_sets:
            set_gids[entry["handle"]] = known_sets[entry["handle"]][0]
            continue
        fields = set_fields(entry, entry["cards"], {}, now=now)
        gid, wrote = await _safe(client, SET_TYPE, entry["handle"], fields, counts, known=known_sets)
        if gid:
            set_gids[entry["handle"]] = gid
        if wrote:
            budget -= 1
            await sleep(WRITE_PAUSE_SECONDS)
    # Existing card page ids first, so related cards point at real pages and every card is
    # written at most once per night (a new card's neighbours fill in the night after).
    card_gids = {card["key"]: known_cards[card_handle(card)][0] for card in cards
                 if card_handle(card) in known_cards}
    for entry in sets:
        ordered = sorted(entry["cards"], key=lambda c: (_number_value(c["number"]), c["provider_id"]))
        for index, card in enumerate(ordered):
            if budget <= 0:
                break
            related = [card_gids[c["key"]] for c in related_cards(ordered, index) if c["key"] in card_gids]
            fields = card_fields(card, set_gid=set_gids.get(entry["handle"]), related=related, now=now)
            gid, wrote = await _safe(client, CARD_TYPE, card_handle(card), fields, counts,
                                     create=fields["noindex"] == "false", known=known_cards)
            if gid:
                card_gids[card["key"]] = gid
            if wrote:
                budget -= 1
                await sleep(WRITE_PAUSE_SECONDS)
    handles = {card["key"]: card_handle(card) for card in cards if card["key"] in card_gids}
    for entry in sets:  # second pass: card lists and top cards now that card ids exist
        fields = set_fields(entry, entry["cards"], card_gids, now=now, card_handles=handles)
        await _safe(client, SET_TYPE, entry["handle"], fields, counts, known=known_sets)
    await link_products(client, product_links(cards, card_gids), counts, sleep=sleep)
    log.info("CARD_PAGES_PASS sets=%s cards=%s written=%s unchanged=%s errors=%s",
             counts["sets"], counts["cards"], counts["written"], counts["unchanged"], counts["errors"])
    return {"mode": "APPLY", "counts": counts}


async def _safe(client, kind, handle, fields, counts, *, create=True, known=None):
    try:
        gid, wrote = await upsert(client, kind, handle, fields, create=create, known=known)
    except Exception as exc:  # noqa: BLE001 - one bad page never stops the pass
        counts["errors"] += 1
        log.warning("CARD_PAGES_WRITE_FAILED kind=%s handle=%s type=%s", kind, handle, type(exc).__name__)
        return None, False
    counts["written" if wrote else "unchanged"] += 1
    return gid, wrote


async def run_loop(pool: Any, settings: Any, actor_user_id: str) -> None:
    """Nightly: refresh prices and stock on every page and add pages for newly priced cards."""
    from .shopify_one_off_jobs import shopify_client_for
    await asyncio.sleep(LOOP_FIRST_DELAY_SECONDS)
    while True:
        if enabled():
            try:
                client = shopify_client_for(settings)
                async with client.session():
                    await run_pass(pool, client, UUID(str(actor_user_id)), apply=True)
            except asyncio.CancelledError:
                raise
            except CardPagesNotReady:
                log.warning("CARD_PAGES_NOT_READY page types missing; nothing written")
            except Exception as exc:  # noqa: BLE001 - background loop must keep running
                log.error("CARD_PAGES_PASS_FAILED type=%s", type(exc).__name__)
        await asyncio.sleep(LOOP_SECONDS)
