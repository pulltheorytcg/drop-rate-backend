"""What feeds the NO_CARDMARKET eBay asking claim (14 Dec 2026), behind
TCG_ASKING_NO_CARDMARKET_FEED_ENABLED (default off).

``ebay_budget`` gives lines with no Cardmarket guide (Naruto Kayou, the Bandai Naruto CCG, sports
cards and figures) 15% of each asking run, but nothing ever named a card for that claim: the
rotation pool reads only cards with a Cardmarket guide of GBP 3 or more in four games, stock is
mapped for those four games only, and both the schedule and the collector refuse the "Unknown"
language every Naruto reference carries. So 7,166 Naruto cards were never asked about.

With the setting on, the claim is fed in this order, inside the same daily cap, hold-back and
per-claim share (the arithmetic stays in ``ebay_budget``; this module only names cards):

1. held Naruto stock: cards in tcg.inventory_items whose catalogue row has a VERIFIED printing
   link to a Naruto reference card. Never rested by the dead-end backoff;
2. a slow rotation through every released Naruto reference card, Kayou first (UK sellers list
   Kayou far more than the 2000s Bandai game), each line in a fixed order so the rotation is
   resumable. A card asked in the last three days, or priced, is skipped (BUSY_SQL); with
   TCG_ASKING_DEAD_END_BACKOFF_ENABLED a card that never priced rests 14 / 30 days.

Sports cards and figures have no reference card (their identity is the catalogue profile), and
``reference_asking_prices`` is keyed by reference card, so they cannot be priced through the
collector yet. This module builds their exact eBay query from the profile and refuses one whose
identity is too thin to name one card; held items are counted in the run plan
(``no_cardmarket_catalogue``) so the gap is visible. Held football cards are collected and stored
by ``catalogue_asking`` (15 Dec 2026, behind TCG_ASKING_SPORTS_CARDS_ENABLED as well) into the
tables of migration ``20261214230000_catalogue_asking_prices.sql`` (applied 14 Dec).
Only allowed sports (allowed_sports, TCG_ALLOWED_SPORTS; football by default) are ever queued.
"""
from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import timedelta
from typing import Any

from .allowed_sports import sport_allowed
from .reference_applicability import DIGITAL_REFERENCE_SQL
from .reference_asking_estimator import NARUTO_SYSTEMS

SETTING = "asking_no_cardmarket_feed_enabled"
# Lines whose references may be asked about with language "Unknown" (and only these).
UNKNOWN_LANGUAGE_SYSTEMS = sorted(NARUTO_SYSTEMS)
CATALOGUE_SYSTEMS = ("SPORTS_CARDS", "FIGURES")
# Rotation order: Kayou first, then the Bandai CCG.
ROTATION_ORDER = ("NARUTO_KAYOU", "NARUTO_BANDAI_LEGACY")
POOL_LIMIT = 15000
POOL_REFRESH = timedelta(hours=1)
QUERY_LIMIT = 100
_pool_cache: dict = {"read_at": None, "rows": None}


def feed_enabled(settings) -> bool:
    return getattr(settings, SETTING, False) is True


# Held Naruto stock, through the same VERIFIED printing link the wide stock read and the one market
# price use. Naruto catalogue rows carry no reliable language, so the link's own language is used.
NARUTO_STOCK_SQL = """select distinct m.source_provider as provider, m.system_code, m.provider_language as language,
       m.provider_id
 from tcg.inventory_items i
 join tcg.catalogue_products p on p.id=i.catalogue_id and p.product_type='CARD'
 join tcg.provider_catalogue_mappings m on m.catalogue_id=p.id and m.provider_entity_type='CARD_PRINTING'
  and m.match_status='VERIFIED' and m.provider_variant_key in ('',coalesce(p.variant,''))
 where i.status in ('APPROVED','DRAFT')
  and m.system_code=any($1::text[])
 order by 2,1,3,4"""

# Every released Naruto reference card, in rotation order. A few thousand index rows; read at most
# once an hour and kept in memory like the guide pool.
#
# Within each line the cards UK sellers actually list come first (15 Dec 2026). Ordered by provider
# id alone, the first 13 hours (116 Kayou cards, 116 calls) went on the badge, EX, figure and "Heaven
# Earth" specials ("kayou-badge:", "kayou-figure:", "kayou-heaven-earth:" sort first) and priced
# none; the UK listings those searches did return were main-box Tier/Wave cards (MR, UR, SP, OR).
# Kayou: main boxes (sets "Kayou T<n> ...") at rarities above SR first, then other releases at those
# rarities, then the common R/SR/NR rarities and badges. Bandai: Super Rare, Rare, then the rest.
# The order only decides which card is asked about next; every listing is still matched exactly.
KAYOU_COMMON_RARITIES = ("R", "SR", "NR", "CC-R", "CC-SR", "BR")
_COMMON_SQL = ",".join(f"'{rarity}'" for rarity in KAYOU_COMMON_RARITIES)
NARUTO_POOL_SQL = f"""select r.provider,r.system_code,r.language,r.provider_id
 from tcg.reference_cards r
 join tcg.reference_sets s using(provider,system_code,language,set_id)
 where r.system_code=any($1::text[])
  and (s.release_date is null or s.release_date<=current_date)
  and not ({DIGITAL_REFERENCE_SQL})
 order by array_position($1::text[],r.system_code),
  case when r.system_code='NARUTO_KAYOU' then
    case when coalesce(r.rarity,'') in ({_COMMON_SQL}) then 2 when s.name ~ '^Kayou T[0-9]' then 0 else 1 end
   else case r.rarity when 'Super Rare' then 0 when 'Rare' then 1 else 2 end end,
  r.provider,r.language,r.provider_id
 limit $2"""

# Held sports cards and figures: the catalogue profile is their identity.
CATALOGUE_STOCK_SQL = """select distinct p.id::text as catalogue_id, pr.system_code, pr.attributes
 from tcg.inventory_items i
 join tcg.catalogue_products p on p.id=i.catalogue_id
 join tcg.catalogue_product_profiles pr on pr.catalogue_id=p.id
 where i.status in ('APPROVED','DRAFT') and pr.system_code=any($1::text[])
 order by 1"""


async def naruto_stock(connection, *, timeout=None):
    rows = await connection.fetch(NARUTO_STOCK_SQL, UNKNOWN_LANGUAGE_SYSTEMS, timeout=timeout)
    return [dict(row) for row in rows]


async def naruto_pool(connection, now, *, timeout=None):
    """The rotation pool, read at most once per POOL_REFRESH."""
    read_at, rows = _pool_cache["read_at"], _pool_cache["rows"]
    if rows is not None and read_at is not None and timedelta(0) <= now - read_at < POOL_REFRESH:
        return rows
    fetched = await connection.fetch(NARUTO_POOL_SQL, list(ROTATION_ORDER), POOL_LIMIT, timeout=timeout)
    rows = [{name: row[name] for name in ("provider", "system_code", "language", "provider_id")}
            for row in fetched]
    _pool_cache.update(read_at=now, rows=rows)
    return rows


def _clean(value: object) -> str:
    return " ".join(str(value).split()) if isinstance(value, (str, int)) and not isinstance(value, bool) else ""


def _has_words(container: str, part: str) -> bool:
    return bool(part) and f" {part.casefold()} " in f" {container.casefold()} "


def sports_card_query(attributes: Mapping[str, Any] | None) -> tuple[str | None, str | None]:
    """``(eBay query, None)`` for one football card, or ``(None, refusal)``.

    Needs the player, the card number, the maker, the set, its season or year and the parallel
    (``Base`` is explicit). Without any of them the query could name more than one card, so it
    is refused rather than guessed. A numbered parallel adds ``/<print run>``.
    """
    card = (attributes or {}).get("sports_card") if isinstance(attributes, Mapping) else None
    if not isinstance(card, Mapping):
        return None, "NOT_A_SPORTS_CARD"
    if not sport_allowed(card.get("sport")):
        return None, "SPORT_NOT_ALLOWED"
    subject, number = _clean(card.get("subject_name")), _clean(card.get("card_number"))
    maker, set_name = _clean(card.get("manufacturer")), _clean(card.get("set_name"))
    season = _clean(card.get("season")) or _clean(card.get("release_year"))
    parallel = _clean(card.get("parallel"))
    missing = [name for name, value in (("subject_name", subject), ("card_number", number),
                                        ("manufacturer", maker), ("set_name", set_name),
                                        ("season", season), ("parallel", parallel)) if not value]
    if missing:
        return None, "IDENTITY_TOO_THIN:" + ",".join(missing)
    print_run = card.get("print_run")
    if print_run is not None and (type(print_run) is not int or print_run < 1):
        return None, "INVALID_PRINT_RUN"
    if parallel.casefold() == "base" and print_run is not None:
        return None, "BASE_WITH_PRINT_RUN"
    parts = [maker]
    if season.casefold() not in set_name.casefold():
        parts.append(season)
    if not _has_words(set_name, maker):
        parts.append(set_name)
    else:
        parts[0] = set_name
    parts += [subject, number]
    if parallel.casefold() != "base":
        parts.append(parallel)
    if print_run is not None:
        parts.append(f"/{print_run}")
    query = " ".join(" ".join(parts).split())
    if len(query) > QUERY_LIMIT:
        return None, "QUERY_EXCEEDS_BROWSE_LIMIT"
    return query, None


def figure_query(attributes: Mapping[str, Any] | None) -> tuple[str | None, str | None]:
    """``(eBay query, None)`` for one figure, or ``(None, refusal)``: maker, line, character, edition."""
    figure = (attributes or {}).get("figure_details") if isinstance(attributes, Mapping) else None
    if not isinstance(figure, Mapping):
        return None, "NOT_A_FIGURE"
    maker, line = _clean(figure.get("manufacturer")), _clean(figure.get("product_line"))
    character, edition = _clean(figure.get("character")), _clean(figure.get("edition"))
    missing = [name for name, value in (("manufacturer", maker), ("product_line", line),
                                        ("character", character)) if not value]
    if missing:
        return None, "IDENTITY_TOO_THIN:" + ",".join(missing)
    query = " ".join(" ".join(part for part in (maker, line, character, edition) if part).split())
    if len(query) > QUERY_LIMIT:
        return None, "QUERY_EXCEEDS_BROWSE_LIMIT"
    return query, None


def catalogue_targets(rows) -> dict:
    """Held sports cards and figures: which would be asked about, and why the rest are refused."""
    ready, refused = [], {}
    for row in rows:
        system, attributes = row.get("system_code"), row.get("attributes")
        if isinstance(attributes, str):
            try:
                attributes = json.loads(attributes)
            except ValueError:
                attributes = None
        if system == "SPORTS_CARDS":
            query, reason = sports_card_query(attributes)
        elif system == "FIGURES":
            query, reason = figure_query(attributes)
        else:
            query, reason = None, "UNSUPPORTED_SYSTEM"
        if query:
            ready.append({"catalogue_id": row.get("catalogue_id"), "system_code": system, "query": query})
        else:
            code = reason.split(":", 1)[0]
            refused[code] = refused.get(code, 0) + 1
    return {"ready": ready, "refused": refused}


async def catalogue_stock(connection, *, timeout=None):
    rows = await connection.fetch(CATALOGUE_STOCK_SQL, list(CATALOGUE_SYSTEMS), timeout=timeout)
    return catalogue_targets([dict(row) for row in rows])
