"""Plan 30 part 2: permanent card and set pages with UK prices (Shopify metaobject pages).

Owner, 13 Dec 2026: "start the card and set pages … we want an automated system".

One page per card printing (``/pages/card/<handle>``) and per set (``/pages/set/<handle>``),
filled from our own data, no paid calls per run:

* **Which cards:** every printing in the sets we stock (live Shopify listings linked to a
  reference printing). First batch: One Piece, English and Japanese. Japanese Pokémon (Plan 31,
  13 Dec): sets we stock first, then every Japanese set with a known English name, newest first,
  at most ``TCG_CARD_PAGES_NEW_PER_PASS`` new pages a night. A Japanese Pokémon card gets a page
  only with an English name (PokeAPI species names, else our own catalogue's name for that exact
  printing); its set only with an English set name (our Japanese set table).
* **One page per printing:** One Piece printings come from two sources (Punk Records and
  Bandai Official) with the same ids; Punk Records is kept, Bandai Official only fills gaps.
* **Price:** the existing rule (``market_price``): eBay UK asking from 3+ distinct sellers,
  else Cardmarket, else no price. The page text shows the figure only ("UK price: £X."), with no
  source and no date (owner decisions of 19 Dec 2026).
* **Price movement:** how far the price moved over 30 and 90 days, only with
  ``TCG_CARD_PAGE_MOVEMENT_ENABLED`` on (default off); see ``card_page_movement``.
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

from . import card_page_movement, market_price
from .drop_rate_estimate_display import add_to_page_cards, page_amount
from .db import user_connection

log = logging.getLogger(__name__)

SETTING = "TCG_CARD_PAGES_ENABLED"
CARD_TYPE = "card"
SET_TYPE = "card_set"
PREFERRED_PROVIDER = "Punk Records"
FALLBACK_PROVIDER = "Bandai Official"
FIRST_BATCH = (("ONE_PIECE_CARD_GAME", "English"), ("ONE_PIECE_CARD_GAME", "Japanese"))
GAME_NAMES = {"ONE_PIECE_CARD_GAME": "One Piece Card Game", "POKEMON_TCG": "Pokémon Trading Card Game"}
POKEMON = "POKEMON_TCG"
JP_POKEMON = (POKEMON, "Japanese")
NEW_PAGES_SETTING = "TCG_CARD_PAGES_NEW_PER_PASS"
NEW_PAGES_DEFAULT = 1000

# TCGdex Japanese set id -> English set name. The names are the catalogue's own spellings in
# tcg_series._POKEMON_JAPANESE (each checked there against its TCGdex id); a test keeps them equal.
# A Japanese set not listed here gets no pages until its English name is added.
JP_POKEMON_SET_NAMES = {
    "S8b": "VMAX Climax", "S12a": "VSTAR Universe",
    "SV1S": "Scarlet ex", "SV1V": "Violet ex", "SV1a": "Triplet Beat", "SV2D": "Clay Burst",
    "SV2P": "Snow Hazard", "SV2a": "Pokémon Card 151", "SV3": "Ruler of the Black Flame",
    "SV3a": "Raging Surf", "SV4K": "Ancient Roar", "SV4M": "Future Flash", "SV4a": "Shiny Treasure ex",
    "SV5K": "Wild Force", "SV5M": "Cyber Judge", "SV5a": "Crimson Haze", "SV6": "Mask of Change",
    "SV6a": "Night Wanderer", "SV7": "Stellar Miracle", "SV7a": "Paradise Dragona",
    "SV8": "Super Electric Breaker", "SV8a": "Terastal Festival ex", "SV9": "Battle Partners",
    "SV9a": "Heat Wave Arena", "SV10": "Glory of Team Rocket", "SV11B": "Black Bolt",
    "SV11W": "White Flare",
    "M1L": "Mega Brave", "M1S": "Mega Symphonia", "M2": "Inferno X", "M2a": "MEGA Dream ex",
    "M3": "Nihil Zero", "M4": "Ninja Spinner", "M5": "Abyss Eye",
}


def new_pages_per_pass() -> int:
    try:
        return max(0, int(os.getenv(NEW_PAGES_SETTING, str(NEW_PAGES_DEFAULT)).strip()))
    except ValueError:
        return NEW_PAGES_DEFAULT
RELATED_CARDS = 6
TOP_CARDS = 10
MAX_SET_CARDS = 1000  # Shopify lists hold up to 1,024 references
LOOP_FIRST_DELAY_SECONDS = 5 * 60
LOOP_CHECK_SECONDS = 60 * 60  # is today's pass finished? (resumes one cut short by a deploy)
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
    parts = [slug(name), slug(card["number"]), slug(card.get("code"))]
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
    return " ".join(p for p in (card["name_en"], card["number"], card.get("code"), label, card["language"]) if p)


def card_fields(card: Mapping[str, Any], *, set_gid: str | None, related: list[str],
                now: datetime, movement: Mapping[int, int] | None = None) -> dict[str, Any]:
    """The card page's fields (strings, as Shopify takes them) plus its digest.

    ``movement`` is this card's earlier prices ({30: pence, 90: pence}); None leaves movement out.
    """
    price = card.get("price") or {}
    minor = price.get("market_value_minor")
    title = card_title(card)
    set_name = set_title(card["set_name_en"])
    rarity = rarity_words(card.get("rarity"))
    # Owner decisions 19 Dec 2026: a public card page's text shows the price as the figure only, with
    # no date and no source. The source stays in the price decision (label, source, match_basis) and
    # the audit; the date stays in the structured price_checked field for an observed price.
    checked = price.get("checked_at")
    checked_date = checked.date().isoformat() if isinstance(checked, datetime) else (
        str(checked)[:10] if checked else now.date().isoformat())
    stock = list(card.get("stock") or [])
    has_value = bool(minor)
    kind = f"{rarity} card" if rarity else "card"
    article = "an" if kind[:1].casefold() in "aeiou" else "a"
    lines = [f"{card['name_en']} {card['number']} is {article} {kind} from "
             f"{set_name} in the {GAME_NAMES.get(card['system_code'], card['system_code'])}, "
             f"{card['language']} printing{', ' + printing_label(card['provider_id']).lower() if printing_label(card['provider_id']) else ''}."]
    pokemon = card["system_code"] == POKEMON
    if card["language"] == "Japanese" and _JAPANESE_RUN.search(_text(card.get("name"))) \
            and _text(card.get("name")) != card["name_en"]:
        lines.append(f"This is the Japanese-language card; its Japanese name is {_text(card['name'])}.")
    # 19 Dec 2026: a card with no price may show its Drop Rate estimate as a plain figure, only with
    # TCG_DROP_RATE_ESTIMATES_PUBLIC_PAGES_ENABLED on, in the page text and the set's card list.
    # The structured price fields (price_gbp, price_checked), search visibility (noindex) and the SEO
    # title still follow the observed price only.
    shown_minor = minor if has_value else page_amount(card)
    if shown_minor:
        lines.append(f"UK price: {money(shown_minor)}.")
    elif pokemon:
        lines.append("No current UK price for this card.")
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
        "price_basis": "",
        "price_sellers": "",
        "price_checked": checked_date if has_value else "",
        "in_stock": json.dumps(stock) if stock else "",
        "related": json.dumps(related) if related else "",
        "intro": description,
        "seo_title": seo_title_text(f"{title} UK Price" + (f" {money(minor)}" if has_value else "")),
        "seo_description": description[:320],
        "noindex": "false" if (has_value or stock) else "true",
    }
    if movement is not None and card_page_movement.enabled():
        moved, sentences = card_page_movement.page_fields(minor if price_quotable(price) else None, movement)
        fields.update(moved)
        if sentences:  # page text only: search titles and descriptions do not carry a daily percentage
            at = lines.index(f"UK price: {money(minor)}.") + 1
            fields["intro"] = " ".join(lines[:at] + sentences + lines[at:])
    return _with_digest(fields, now)


def card_table(cards: list[Mapping[str, Any]], card_handles: Mapping[str, str]) -> list[dict[str, Any]]:
    """Every card of the set for the set page's list (a JSON field: Liquid lists stop at 50).

    ``h`` (the card page address) only for cards that have a page.
    """
    ordered = sorted(cards, key=lambda c: (_number_value(c["number"]), c["provider_id"]))
    rows = []
    for card in ordered:
        minor = (card.get("price") or {}).get("market_value_minor") or page_amount(card)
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
    top = sorted((c for c in priced if c.get("named", True)),
                 key=lambda c: -c["price"]["market_value_minor"])[:TOP_CARDS]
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
        "code": card_set.get("code") or set_code(card_set["name_en"]),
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


# --- Weekly improver changes (Plan 31) -------------------------------------------------------
# The weekly improver records changes in tcg.seo_page_changes (search title, search description,
# which cards the related row features). They sit on top of the page built from data, so undoing
# one (tcg_private.seo_change_revert) puts the built text back the same night. A change that would
# show a price the page itself does not show, or breaks the length limits, is skipped and logged.

OVERRIDE_FIELDS = {CARD_TYPE: {"seo_title", "seo_description", "related"},
                   SET_TYPE: {"seo_title", "seo_description"}}
SEO_DESCRIPTION_MAX = 320
_MONEY_RE = re.compile(r"£\s?[\d,]+(?:\.\d{1,2})?")
# A stored title or description never holds a price figure that could go stale: it holds this token, filled
# here each night from the page's own price_gbp; with no price the change is skipped and the built text
# stays. The £0.00 inside is deliberate: code from before this token (a rolled-back deploy) reads it as a
# price the page does not show and skips the change, so the raw token can never reach a public page.
PRICE_TOKEN = "{price:£0.00}"


def override_map(raw: Any) -> dict[tuple[str, str], dict[str, str]]:
    """{(kind, handle): {field: value}} from tcg_private.seo_page_overrides()."""
    rows = json.loads(raw) if isinstance(raw, str) else (raw or [])
    out: dict[tuple[str, str], dict[str, str]] = {}
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        kind, field = str(row.get("kind") or ""), str(row.get("field") or "")
        if field in OVERRIDE_FIELDS.get(kind, set()):
            out.setdefault((kind, str(row.get("handle") or "")), {})[field] = str(row.get("value") or "")
    return out


def _amounts(text: str) -> set[str]:
    return {re.sub(r"\s", "", m) for m in _MONEY_RE.findall(text or "")}


def _with_price(text: str, built: Mapping[str, Any]) -> str | None:
    """The text with the page's own price in place of the token; None when it cannot be filled."""
    if PRICE_TOKEN in text:
        try:
            price = money(round(float(built.get("price_gbp") or 0) * 100))
        except (TypeError, ValueError, OverflowError):
            price = ""
        if not price:
            return None
        text = text.replace(PRICE_TOKEN, price)
    return None if "{" in text or "}" in text else text


def checked_override(field: str, value: str, built: Mapping[str, Any],
                     gid_for: Any = None) -> str | None:
    """The value to write, or None when the change is not safe to apply."""
    if field == "related":
        try:
            handles = json.loads(value)
        except ValueError:
            return None
        gids = [gid_for(h) for h in handles if isinstance(h, str)] if gid_for and isinstance(handles, list) else []
        gids = list(dict.fromkeys(g for g in gids if g))[:RELATED_CARDS]
        return json.dumps(gids) if gids else None
    text = _with_price(_text(value), built)
    if text is None:
        return None
    if field == "seo_title":
        if not text.endswith(SUFFIX):
            text += SUFFIX
        if not len(SUFFIX) + 10 <= len(text) <= SEO_TITLE_MAX:
            return None
    elif field == "seo_description":
        if not 50 <= len(text) <= SEO_DESCRIPTION_MAX:
            return None
    else:
        return None
    # Never a price the page does not already show (prices change only through the price rule).
    shown = _amounts(" ".join(str(built.get(k) or "") for k in ("intro", "seo_title", "seo_description")))
    if built.get("price_gbp"):
        shown.add(money(round(float(built["price_gbp"]) * 100)))
    if not _amounts(text) <= shown:
        return None
    return text


def with_overrides(fields: Mapping[str, Any], changes: Mapping[str, str] | None, *, now: datetime,
                   counts: dict[str, Any] | None = None, gid_for: Any = None) -> dict[str, Any]:
    """The built page with its live improver changes applied, digest recomputed."""
    if not changes:
        return dict(fields)
    base = {k: v for k, v in fields.items() if k not in {"data_digest", "refreshed_at"}}
    applied = False
    for field, value in sorted(changes.items()):
        safe = checked_override(field, value, base, gid_for)
        if safe is None:
            if counts is not None:
                counts["overrides_rejected"] = counts.get("overrides_rejected", 0) + 1
            log.warning("CARD_PAGES_OVERRIDE_SKIPPED field=%s", field)
            continue
        base[field] = safe
        applied = True
        if counts is not None:
            counts["overrides_applied"] = counts.get("overrides_applied", 0) + 1
    return _with_digest(base, now) if applied else dict(fields)


async def load_overrides(pool: Any, actor_user_id: UUID) -> dict[tuple[str, str], dict[str, str]]:
    """Live improver changes; none (and the pass carries on) when they cannot be read."""
    try:
        async with user_connection(pool, actor_user_id, f"card-pages-overrides:{uuid4()}",
                                   readonly_snapshot=True) as connection:
            return override_map(await connection.fetchval("select tcg_private.seo_page_overrides()"))
    except Exception as exc:  # noqa: BLE001 - pages are still written as built
        log.warning("CARD_PAGES_OVERRIDES_UNAVAILABLE type=%s", type(exc).__name__)
        return {}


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
       rc.rarity, rs.name as set_name, rs.release_date, rc.image_url,
       (select en.name from tcg.reference_cards en
         where en.provider = rc.provider and en.system_code = rc.system_code
           and en.language = 'English' and en.provider_id = rc.provider_id limit 1) as name_en,
       -- 14 Dec: the same printing id's English name from the other library (e.g. Bandai Official
       -- for a Punk Records Japanese-only card), only when that library gives exactly one name.
       -- Providers are listed first so the lookup uses the primary key (provider leads it): without
       -- that it scanned the key per card, about 39 s for One Piece Japanese, over the 15 s limit.
       (select case when count(distinct en.name) = 1 then min(en.name) end
          from (select distinct provider from tcg.reference_sets
                 where system_code = rc.system_code and language = 'English') p
          join tcg.reference_cards en on en.provider = p.provider and en.system_code = rc.system_code
           and en.language = 'English' and en.provider_id = rc.provider_id
         where en.provider <> rc.provider) as name_en_other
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


# Japanese Pokémon sets with an English name (all of them, not only stocked ones).
JP_POKEMON_SETS_SQL = """
select provider, system_code, language, set_id from tcg.reference_sets
where system_code = 'POKEMON_TCG' and language = 'Japanese' and set_id = any($1::text[])
"""

# Our own catalogue's English name for an exact Japanese Pokémon printing (verified links only):
# covers trainers and items the species list cannot name.
JP_POKEMON_CATALOGUE_NAMES_SQL = """
select m.source_provider as provider, m.provider_id, p.name
from tcg.provider_catalogue_mappings m
join tcg.catalogue_products p on p.id = m.catalogue_id
where m.provider_entity_type = 'CARD_PRINTING' and m.match_status = 'VERIFIED'
  and m.system_code = 'POKEMON_TCG' and m.provider_language = 'Japanese' and p.language = 'Japanese'
"""


def catalogue_name_map(rows: Iterable[Mapping[str, Any]]) -> dict[tuple[str, str], str]:
    """(provider, printing id) -> English name, only where every linked catalogue row agrees."""
    seen: dict[tuple[str, str], set[str]] = {}
    for row in rows:
        name = _text(row.get("name"))
        seen.setdefault((str(row["provider"]), str(row["provider_id"])), set()).add(
            name if name and _LATIN.search(name) and not _JAPANESE_RUN.search(name) else "")
    return {key: next(iter(names)) for key, names in seen.items() if len(names) == 1 and "" not in names}


# "Trainer's Pokémon" cards (Journey Together, Destined Rivals, Battle Partners, Glory of Team Rocket):
# the trainers' official English names. Only the owner part is matched here; the Pokémon part must
# still be a known species, else the card gets no name.
TRAINER_OWNERS = {
    "N": "N's", "ナンジャモ": "Iono's", "ペパー": "Arven's", "シロナ": "Cynthia's", "ヒビキ": "Ethan's",
    "ホップ": "Hop's", "リーリエ": "Lillie's", "カスミ": "Misty's", "マリィ": "Marnie's", "ダイゴ": "Steven's",
}


def japanese_pokemon_name(card: Mapping[str, Any], catalogue: Mapping[tuple[str, str], str]) -> str | None:
    """English name for a Japanese Pokémon printing, or None (then it gets no page)."""
    from .pokemon_japanese_names import english_pokemon_name
    name = english_pokemon_name(card.get("name"))
    if not name:
        owner = re.match(r"^(.+?)の(.+)$", unicodedata.normalize("NFKC", _text(card.get("name"))))
        if owner and owner.group(1) in TRAINER_OWNERS:
            pokemon = english_pokemon_name(owner.group(2))
            name = f"{TRAINER_OWNERS[owner.group(1)]} {pokemon}" if pokemon else None
    return name or catalogue.get((card["provider"], card["provider_id"]))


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


BATCH_SCOPE = FIRST_BATCH + (JP_POKEMON,)


async def load_batch(connection: Any, *, now: datetime, scope=BATCH_SCOPE, with_prices: bool = True) -> dict[str, Any]:
    """Sets and card printings of the batch; ``with_prices=False`` leaves pricing to the caller (the pass
    prices a few sets at a time so a restart does not repeat it all)."""
    stocked = [dict(r) for r in await connection.fetch(STOCKED_SETS_SQL, json.dumps([list(s) for s in scope]))]
    stocked_keys = {(r["system_code"], r["language"], r["set_id"]) for r in stocked}
    if JP_POKEMON in scope:
        for r in await connection.fetch(JP_POKEMON_SETS_SQL, sorted(JP_POKEMON_SET_NAMES)):
            r = dict(r)
            if (r["system_code"], r["language"], r["set_id"]) not in stocked_keys:
                stocked.append(r)
    if not stocked:
        return {"sets": [], "cards": []}
    rows = [dict(r) for r in await connection.fetch(CARDS_SQL, json.dumps(stocked, default=str))]
    for row in rows:
        if row["system_code"] == POKEMON:
            # TCGdex English ids are another numbering; an equal id is not the same card (13 Dec: 14 clash).
            row["name_en"] = None
    cards = choose_printings(rows)
    catalogue_names: dict[tuple[str, str], str] = {}
    if any(c["system_code"] == POKEMON and c["language"] == "Japanese" for c in cards):
        catalogue_names = catalogue_name_map(dict(r) for r in await connection.fetch(JP_POKEMON_CATALOGUE_NAMES_SQL))
    stock_rows = [dict(r) for r in await connection.fetch(STOCK_SQL)]
    en_sets: dict[str, str] = {}
    for provider in {c["provider"] for c in cards}:
        for r in await connection.fetch(EN_SET_NAMES_SQL, provider, "ONE_PIECE_CARD_GAME"):
            code = set_code(r["name"])
            if code:
                en_sets.setdefault(code, r["name"])
                en_sets.setdefault("key:" + code_key(code), r["name"])
    names: dict[str, str] = {}
    for system in sorted({c["system_code"] for c in cards if c["language"] == "Japanese" and c["system_code"] != POKEMON}):
        names.update(english_name_map(dict(r) for r in await connection.fetch(NAME_PAIRS_SQL, system)))
    for card in cards:
        card["key"] = "|".join((card["provider"], card["system_code"], card["language"], card["provider_id"]))
        card["number"] = _text(card["card_number"])
        if card["system_code"] == POKEMON and card["language"] == "Japanese":
            _japanese_pokemon(card, catalogue_names)
            continue
        card["name_en"] = _text(card.get("name_en") or card["name"])
        other = _text(card.get("name_en_other"))
        if not _LATIN.search(card["name_en"]) and other and _LATIN.search(other) and not _JAPANESE_RUN.search(other):
            legacy = _derived_card_handle(card["name_en"], card)
            card["name_en"] = other
            if legacy != _derived_card_handle(card["name_en"], card):
                card["handle_legacy"] = legacy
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
    for card in cards:
        identity = (card["provider"], card["system_code"], card["language"], card["provider_id"])
        card["stock"] = list(dict.fromkeys(
            r["product"] for r in stock_rows
            if (r["provider"], r["system_code"], r["language"], r["provider_id"]) == identity
            and stock_matches_set(r.get("catalogue_set"), card["set_name"])))
    prices = await price_printings(connection, cards, now=now) if with_prices else {}
    for card in cards:
        card["price"] = prices.get(card["key"])
    sets: dict[tuple, dict[str, Any]] = {}
    unnamed_sets: set[tuple] = set()
    for card in cards:
        if card.get("set_name_en") is None:  # a Japanese Pokémon set without an English name: no pages
            unnamed_sets.add((card["system_code"], card["language"], card["set_id"]))
            continue
        if card["system_code"] == POKEMON:
            key = (card["system_code"], card["language"], card["set_id"])
        else:
            key = (card["system_code"], card["language"], set_code(card["set_name"]) or card["set_id"])
        entry = sets.setdefault(key, {"system_code": card["system_code"], "language": card["language"],
                                      "name_en": card["set_name_en"], "release_date": card.get("release_date"),
                                      "name_legacy": card["set_name_legacy"], "set_id": card["set_id"],
                                      "code": card.get("code") or "",
                                      "stocked": (card["system_code"], card["language"], card["set_id"]) in stocked_keys,
                                      "cards": []})
        entry["cards"].append(card)
    for entry in sets.values():
        if not entry["code"]:
            del entry["code"]
        entry["handle"] = set_handle(entry)
        legacy = set_handle({"name_en": entry["name_legacy"], "language": entry["language"]})
        if legacy != entry["handle"]:
            entry["handle_legacy"] = legacy
    cards = [c for c in cards if c.get("set_name_en") is not None]
    link_twins(cards)
    return {"sets": sorted(sets.values(), key=set_priority), "cards": cards,
            "unnamed_sets": sorted("/".join(k) for k in unnamed_sets)}


def set_priority(entry: Mapping[str, Any]) -> tuple:
    """One Piece as before; then Japanese Pokémon sets we stock; then the rest, newest first."""
    release = entry.get("release_date")
    return (entry["system_code"] == POKEMON, not entry.get("stocked", True),
            -(release.toordinal() if entry["system_code"] == POKEMON and release else 0),
            entry["language"], str(entry["set_id"]))


def _japanese_pokemon(card: dict[str, Any], catalogue_names: Mapping[tuple[str, str], str]) -> None:
    """English name, set name and set code for a Japanese Pokémon printing (in place)."""
    name = japanese_pokemon_name(card, catalogue_names)
    card["number"] = printed_number(card["number"])
    card["named"] = bool(name)
    card["name_en"] = name or _text(card["name"])
    card["code"] = str(card["set_id"])
    english_set = JP_POKEMON_SET_NAMES.get(str(card["set_id"]))
    card["set_name_en"] = f"{english_set} ({card['set_id']})" if english_set else None
    card["set_name_legacy"] = card["set_name_en"]


def printed_number(number: str) -> str:
    """"067/083" as printed on a modern Japanese card; our library stores "067/83" (13 Dec)."""
    match = re.fullmatch(r"(\d{3})/(\d{1,2})", number or "")
    return f"{match.group(1)}/{int(match.group(2)):03d}" if match else number


def link_twins(cards: list[dict[str, Any]]) -> None:
    """The same printing in the other language, where our library pairs them by printing id.

    One Piece only: Japanese and English printings share ids there. Pokémon ids are not shared
    (Japanese and English numbering differ), so Pokémon cards get no twin.
    """
    by_id: dict[tuple, list[dict[str, Any]]] = {}
    for card in cards:
        if card["system_code"] != POKEMON:
            by_id.setdefault((card["provider"], card["system_code"], card["provider_id"]), []).append(card)
    for group in by_id.values():
        if len(group) != 2 or group[0]["language"] == group[1]["language"]:
            continue
        group[0]["twin"], group[1]["twin"] = group[1]["key"], group[0]["key"]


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
        asking = views.get(card["key"])
        # A One Piece printing is one printing: its printing guide is quoted as "Normal".
        finish = "Normal"
        if card["system_code"] == POKEMON:
            # A Pokémon printing id can be quoted in one finish (Holofoil for an ex) or several;
            # only a single quoted finish is this card's own, and asking in another finish is dropped.
            finish = single_finish(quoted)
            if asking and finish and asking.get("finish") and \
                    asking["finish"] != market_price.ASKING_FINISHES.get(finish):
                asking = None
        cardmarket = market_price.cardmarket_quote(quoted, finish=finish, language=card["language"],
                                                   checked=checked, now=now) if finish else None
        decision = market_price.decide(asking=asking, cardmarket_minor=cardmarket)
        if (decision["source"] == market_price.CARDMARKET
                and not market_price.cardmarket_verified(quoted, card["provider_id"])):
            # Lead decision 14 Dec 2026: an unverified parallel price is not shown as a fact anywhere
            # on the store (card page, top cards, totals, averages, index). Stored prices unchanged.
            decision = {"market_value_minor": None, "source": None, "label": "No verified UK price",
                        "seller_count": None, "checked_at": None}
        if decision["source"] == market_price.CARDMARKET:
            decision["checked_at"] = checked
            # How the Cardmarket product was matched to this printing (lead decision 14 Dec: only an
            # exact product match may be quoted by name in public writing; see price_quotable).
            decision["match_basis"] = ",".join(sorted({
                match_basis(q) for q in (quoted or []) if isinstance(q, dict)
                and q.get("source") in market_price.CARDMARKET_QUOTE_SOURCES}))
        out[card["key"]] = decision
    return out


TCGDEX_EXACT = "TCGDEX_CARD_CARDMARKET_ID"
# Match bases that tie a guide to its exact Cardmarket product: the parallel guard's list (#1650) plus
# TCGdex's own per-card Cardmarket product.
EXACT_BASES = market_price.VERIFIED_PARALLEL_BASES | {TCGDEX_EXACT}


def match_basis(quote: Mapping[str, Any]) -> str:
    """How a Cardmarket quote was tied to this printing. TCGdex quotes come from the card's own
    Cardmarket product (TCGdex holds the id), so they count as exact; bulk-feed quotes carry their own."""
    if quote.get("source") == "TCGDEX_CARDMARKET":
        return TCGDEX_EXACT
    return str(quote.get("match_basis") or "UNKNOWN")


def price_quotable(price: Mapping[str, Any] | None) -> bool:
    """Whether a card's price may be named with the card in public writing (lead decision 14 Dec 2026).

    Only eBay UK asking from three or more sellers, or a Cardmarket price matched to the exact
    Cardmarket product. A name-and-number-only match (common for parallels and alternate arts) is
    never quoted: on 14 Dec it put a single EUR 4,210 trend value on OP-17's Luffy EB04-061 Parallel 2.
    """
    price = price or {}
    if not price.get("market_value_minor"):
        return False
    if price.get("source") == market_price.EBAY_ASKING:
        return isinstance(price.get("seller_count"), int) and price["seller_count"] >= market_price.MIN_SELLERS
    if price.get("source") == market_price.CARDMARKET:
        bases = [b for b in str(price.get("match_basis") or "").split(",") if b]
        return bool(bases) and all(b in EXACT_BASES for b in bases)
    return False


def single_finish(quotes: Any) -> str | None:
    """The one finish a printing's Cardmarket quotes are in, or None if none or several."""
    if not isinstance(quotes, list):
        return None
    finishes = {q.get("finish") for q in quotes if isinstance(q, dict)
                and q.get("source") in market_price.CARDMARKET_QUOTE_SOURCES
                and q.get("physical_valuation_eligible") is not False}
    finishes.discard(None)
    if len(finishes) != 1:
        return None
    finish = finishes.pop()
    return finish if finish in market_price.QUOTE_FINISHES else None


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


_REPRINT_RE = re.compile(r"_r\d+$")


def handle_owners(cards: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """{page address: the one printing that owns it}.

    One Piece reprints ("OP03-003_r1" in a starter deck) have the original's name, number and
    language, so the same address. The original printing always owns it, whatever the set order
    (14 Dec 2026: 47 shared addresses; before, whichever was written last won the page).
    """
    owners: dict[str, tuple] = {}
    for card in cards:
        if not card.get("named", True):
            continue
        rank = (bool(_REPRINT_RE.search(str(card["provider_id"]))), str(card["provider_id"]), card["key"])
        handle = card_handle(card)
        if handle not in owners or rank < owners[handle]:
            owners[handle] = rank
    return {handle: rank[2] for handle, rank in owners.items()}


def _group(card: Mapping[str, Any]) -> str:
    return f"{card['system_code']}/{card['language']}"


def _counts(cards: list[Mapping[str, Any]]) -> dict[str, int]:
    priced = lambda c: bool((c.get("price") or {}).get("market_value_minor"))  # noqa: E731
    return {"cards": len(cards), "cards_named": sum(1 for c in cards if c.get("named", True)),
            "cards_priced": sum(1 for c in cards if priced(c)),
            "cards_in_stock": sum(1 for c in cards if c.get("stock")),
            "cards_indexable": sum(1 for c in cards if c.get("named", True) and (priced(c) or c.get("stock")))}


def name_check_sample(cards: list[Mapping[str, Any]], size: int = 20) -> list[dict[str, Any]]:
    """An even spread of named Japanese Pokémon cards with a page, for a person to check names."""
    pool = [c for c in cards if c["system_code"] == POKEMON and c.get("named")
            and ((c.get("price") or {}).get("market_value_minor") or c.get("stock"))]
    step = max(1, len(pool) // size)
    return [{"japanese": _text(c["name"]), "english": c["name_en"], "title": card_title(c),
             "set": set_title(c["set_name_en"]), "handle": card_handle(c),
             "price": money((c.get("price") or {}).get("market_value_minor")),
             "basis": (c.get("price") or {}).get("label"), "stock": len(c.get("stock") or [])}
            for c in pool[::step][:size]]


async def run_pass(pool: Any, client: Any, actor_user_id: UUID, *, apply: bool, limit: int | None = None,
                   new_pages: int | None = None, now: datetime | None = None,
                   sleep=asyncio.sleep) -> dict[str, Any]:
    """Build every page of the batch; with ``apply`` write the changed ones. Never deletes.

    ``limit`` caps writes of any kind; ``new_pages`` caps pages made for the first time (default
    ``TCG_CARD_PAGES_NEW_PER_PASS``), so a large line arrives over several nights inside
    Shopify's limits. Existing pages are always refreshed.
    """
    now = now or datetime.now(timezone.utc)
    async with user_connection(pool, actor_user_id, f"card-pages:{uuid4()}", readonly_snapshot=True) as connection:
        # A dry run prices everything for its sample; a real pass prices set by set below.
        batch = await load_batch(connection, now=now, with_prices=not apply)
    sets, cards = batch["sets"], batch["cards"]
    counts: dict[str, Any] = {"sets": len(sets), **_counts(cards), "written": 0, "unchanged": 0, "errors": 0,
                              "created": 0, "sets_deferred": 0, "duplicate_handles": 0}
    groups: dict[str, list] = {}
    for card in cards:
        groups.setdefault(_group(card), []).append(card)
    counts["by_group"] = {group: {**_counts(members), "sets": sum(1 for e in sets if _group(e) == group)}
                          for group, members in sorted(groups.items())}
    counts["sets_without_english_name"] = batch.get("unnamed_sets", [])
    if not apply:
        sample = [{"handle": card_handle(c), "title": card_title(c),
                   "price": money((c.get("price") or {}).get("market_value_minor")),
                   "basis": (c.get("price") or {}).get("label")} for c in cards[:10]]
        return {"mode": "DRY_RUN", "counts": counts, "sample": sample, "name_check": name_check_sample(cards),
                "sets": [{"handle": s["handle"], "cards": len(s["cards"]), "stocked": s.get("stocked", True)}
                         for s in sets]}
    if not await page_types_ready(client):
        raise CardPagesNotReady("The Shopify page types card and card_set do not exist yet")
    from . import card_pages_progress as progress
    from . import set_guides  # Plan 31: price marks feed the set guides and the monthly index
    today = now.date()
    done = await progress.get(pool, actor_user_id, today)
    if done["finished_at"]:  # today's pass already finished: this one (e.g. a founder's) starts over
        done = {"done": set(), "coverage": {}}
    counts["resumed_sets"] = len(done["done"])
    overrides = await load_overrides(pool, actor_user_id)
    budget = limit if limit is not None else 10 ** 9
    fresh = new_pages if new_pages is not None else new_pages_per_pass()
    movement = await card_page_movement.prepare(pool, client, actor_user_id, CARD_TYPE,
                                                {c["system_code"] for c in cards}, today=today, counts=counts)
    known_sets = await existing_pages(client, SET_TYPE)
    known_cards = await existing_pages(client, CARD_TYPE)
    keep_existing_addresses(sets, cards, known_sets, known_cards)
    set_gids: dict[str, str] = {entry["handle"]: known_sets[entry["handle"]][0]
                                for entry in sets if entry["handle"] in known_sets}
    deferred: set[str] = set()
    # Existing card page ids first, so related cards point at real pages and every card is
    # written at most once per night (a new card's neighbours fill in the night after).
    owners = handle_owners(cards)
    card_gids = {card["key"]: known_cards[card_handle(card)][0] for card in cards
                 if card_handle(card) in known_cards and owners.get(card_handle(card)) == card["key"]}
    coverage = dict(done["coverage"])
    # 14 Dec 2026: the pass works a slice of sets at a time (price, write, record as done), so a deploy
    # part-way through costs one slice, not the whole night; sets finished earlier today are skipped.
    todo = [entry for entry in sets if entry["handle"] not in done["done"]]
    for group in slices(todo):
        group_cards = [card for entry in group for card in entry["cards"]]
        async with user_connection(pool, actor_user_id, f"card-pages-prices:{uuid4()}",
                                   readonly_snapshot=True) as connection:
            prices = await price_printings(connection, group_cards, now=now)
            for card in group_cards:
                card["price"] = prices.get(card["key"])
            # A separate field, off unless TCG_DROP_RATE_ESTIMATES_PUBLIC_PAGES_ENABLED: price marks,
            # counts, top cards, guides and the price index keep reading card["price"] only.
            await add_to_page_cards(connection, group_cards, now=now)
        guide_marks = await set_guides.prepare(pool, actor_user_id, group_cards, now=now, counts=counts)
        finished: list[str] = []
        for entry in group:
            if entry["handle"] not in set_gids:
                if fresh <= 0 or budget <= 0:  # tonight's new pages are used up: this set starts another night
                    deferred.add(entry["handle"])
                    counts["sets_deferred"] += 1
                    continue
                fields = set_fields(entry, entry["cards"], {}, now=now)
                gid, wrote = await _safe(client, SET_TYPE, entry["handle"], fields, counts, known=known_sets)
                if not gid:
                    deferred.add(entry["handle"])
                    continue
                set_gids[entry["handle"]] = gid
                if wrote:
                    budget -= 1
                    fresh -= 1
                    counts["created"] += 1
                    await sleep(WRITE_PAUSE_SECONDS)
            ordered = sorted(entry["cards"], key=lambda c: (_number_value(c["number"]), c["provider_id"]))
            for index, card in enumerate(ordered):
                if budget <= 0:
                    break
                if not card.get("named", True):  # no English name: no page (it stays in the set's list)
                    continue
                handle = card_handle(card)
                if owners.get(handle) != card["key"]:  # two printings may never share one page
                    counts["duplicate_handles"] += 1
                    continue
                neighbours = [card_gids[c["key"]] for c in related_cards(ordered, index) if c["key"] in card_gids]
                twin = card_gids.get(card.get("twin") or "")
                related = ([twin] if twin else []) + [gid for gid in neighbours if gid != twin]
                fields = card_fields(card, set_gid=set_gids.get(entry["handle"]), related=related[:RELATED_CARDS],
                                     now=now, movement=None if movement is None else movement.get(card["key"], {}))
                fields = with_overrides(fields, overrides.get((CARD_TYPE, handle)), now=now,
                                        counts=counts, gid_for=lambda h: (known_cards.get(h) or (None,))[0])
                is_new = handle not in known_cards
                gid, wrote = await _safe(client, CARD_TYPE, handle, fields, counts,
                                         create=fields["noindex"] == "false" and fresh > 0, known=known_cards)
                if gid:
                    card_gids[card["key"]] = gid
                if wrote:
                    budget -= 1
                    if is_new:
                        fresh -= 1
                        counts["created"] += 1
                    await sleep(WRITE_PAUSE_SECONDS)
            # The set's card list, top cards and guide, now that its card ids exist.
            handles = {card["key"]: card_handle(card) for card in entry["cards"] if card["key"] in card_gids}
            fields = set_fields(entry, entry["cards"], card_gids, now=now, card_handles=handles)
            fields = set_guides.guided_fields(fields, entry, handles=handles, marks=guide_marks, now=now)
            fields = with_overrides(fields, overrides.get((SET_TYPE, entry["handle"])), now=now, counts=counts)
            await _safe(client, SET_TYPE, entry["handle"], fields, counts, known=known_sets)
            finished.append(entry["handle"])
        coverage.update(guide_marks.get("coverage") or {})
        if finished:
            counts["sets_done"] = await progress.mark(pool, actor_user_id, today, finished,
                                                      guide_marks.get("coverage") or {})
    await link_products(client, product_links(cards, card_gids), counts, sleep=sleep)
    try:  # Plan 31: monthly UK price index pages, from the same price marks
        from . import price_index
        await price_index.run_pass(pool, client, actor_user_id, now=now, counts=counts, coverage=coverage)
    except Exception as exc:  # noqa: BLE001 - the index never stops the card pages
        counts["index_error"] = type(exc).__name__
        log.warning("PRICE_INDEX_PASS_FAILED type=%s", type(exc).__name__)
    await progress.finish(pool, actor_user_id, today, {k: v for k, v in counts.items()
                                                       if k not in ("by_group", "sets_without_english_name")})
    log.info("CARD_PAGES_PASS sets=%s cards=%s written=%s created=%s unchanged=%s errors=%s deferred_sets=%s "
             "resumed_sets=%s movement=%s", counts["sets"], counts["cards"], counts["written"], counts["created"],
             counts["unchanged"], counts["errors"], counts["sets_deferred"], counts["resumed_sets"],
             counts.get("movement", "OFF"))
    return {"mode": "APPLY", "counts": counts}


SLICE_CARDS = 600  # cards priced and written between progress records (about a minute of pricing)


def slices(sets: list[Mapping[str, Any]], size: int | None = None) -> list[list[Mapping[str, Any]]]:
    """Consecutive sets grouped until each group holds about ``size`` cards (a set is never split)."""
    size = size or SLICE_CARDS
    out: list[list[Mapping[str, Any]]] = []
    current: list[Mapping[str, Any]] = []
    total = 0
    for entry in sets:
        current.append(entry)
        total += len(entry["cards"])
        if total >= size:
            out.append(current)
            current, total = [], 0
    if current:
        out.append(current)
    return out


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
    """Daily: refresh prices and stock on every page and add pages for newly priced cards.

    Checks every hour whether today's (UTC) pass has finished; if not, runs it, carrying on from the
    sets already done today. A deploy part-way through therefore costs one slice, not the day.
    """
    from . import card_pages_progress as progress
    from .shopify_one_off_jobs import shopify_client_for
    await asyncio.sleep(LOOP_FIRST_DELAY_SECONDS)
    finished_on = None  # backstop if the progress record cannot be read: at most one full pass a day
    while True:
        today = datetime.now(timezone.utc).date()
        due = enabled() and finished_on != today
        if due:
            try:
                due = not (await progress.get(pool, UUID(str(actor_user_id)), today))["finished_at"]
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - without the record, run the pass anyway
                log.warning("CARD_PAGES_PROGRESS_UNREADABLE type=%s", type(exc).__name__)
        if due:
            try:
                client = shopify_client_for(settings)
                async with client.session():
                    await run_pass(pool, client, UUID(str(actor_user_id)), apply=True)
                finished_on = today
            except asyncio.CancelledError:
                raise
            except CardPagesNotReady:
                log.warning("CARD_PAGES_NOT_READY page types missing; nothing written")
            except Exception as exc:  # noqa: BLE001 - background loop must keep running
                log.error("CARD_PAGES_PASS_FAILED type=%s", type(exc).__name__)
        await asyncio.sleep(LOOP_CHECK_SECONDS)
