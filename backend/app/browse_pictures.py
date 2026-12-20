"""Products with a picture first in the default browse order (owner, 20 Dec 2026).

Owner: products we have no picture for are not hidden ("They still are on there"); the default
order should lead with what people want to see. So, when nobody has chosen an order and the list
is in its default value order (``browse_order``), rows that show a picture come before rows that
show none; inside each group the order is exactly as before (highest value first, unpriced rows
last in name order). Nothing is removed: search, set pages, counts, saved items, collections,
direct links, add-to-collection and scan results are untouched, and a chosen order (including a
chosen value order) is never changed.

Switch ``TCG_BROWSE_PICTURE_FIRST_ENABLED`` (default off). Off: nothing here changes a query or a
result.

Picture state, from data already held (no outbound call, no per-request scan of a whole game):

``0`` shows a picture, ``2`` shows none, ``1`` not known (placed between the two).

* Card library, sealed and catalogue cards (SQL): the shown-price sweep stores, beside each row's
  shown figure, whether the decorated row the browser shows has a picture
  (``tcg.catalogue_shown_prices.picture_rank``, migration 20261220200000). A value page reads one
  index range per picture group. Rows written before that column: ``1``.
* Magic and Lorcana files: the picture link is built from the stored Scryfall / Lorcast id
  (``r2_first_service.scryfall_image`` / ``lorcast_image``); none: ``2``.
* Yu-Gi-Oh! file: our stored copy list (``yugioh_pictures.pictured_printings``, in memory);
  the list unreadable: ``1``.
* Football checklist: ``0`` only with a verified stored copy of that card's checklist picture
  (``tcg.reference_image_mirrors``), otherwise ``1``: its pictures come from CardSight when a card
  is viewed, so whether one exists is not known in advance. The CardSight display cache is NOT
  read for this: its own terms note says it is never used as evidence or coverage.
* Other file catalogues (reviewed figures, the Card Collector Capital baseball files) have no
  picture feed: ``2``.
* Sports and figure rows merged with database rows (``r2_collectible_browse``): the rule above
  for file rows, the decorated row's picture for database rows.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re

log = logging.getLogger(__name__)

SETTING = "TCG_BROWSE_PICTURE_FIRST_ENABLED"
_ON = {"1", "true", "yes", "on"}
SHOWN, UNKNOWN, NONE = 0, 1, 2
VALUE_SORTS = ("value_desc", "value_asc")
FOOTBALL = ("SPORTS_CARDS", "sportscardchecklist")
_PICTURE_FIELDS = ("display_image_url", "image_url", "fallback_image_url", "r2_image_url",
                   "owner_inventory_image_path")


def enabled() -> bool:
    return os.getenv(SETTING, "false").strip().lower() in _ON


def applies(*, requested_sort: str, sort: str, q: str = "") -> bool:
    """Only the default order (nobody chose one), only when that default is a value order."""
    return enabled() and not requested_sort and sort in VALUE_SORTS and not str(q or "").strip()


def _has(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def row_rank(row: dict) -> int:
    """The picture state of a decorated browse row (database row, or a file row after ``_view``)."""
    if not isinstance(row, dict):
        return UNKNOWN
    if (row.get("system_code"), row.get("provider")) == FOOTBALL:
        return SHOWN if row.get("picture_copy_held") is True else UNKNOWN
    if any(_has(row.get(name)) for name in _PICTURE_FIELDS):
        return SHOWN
    path = row.get("reference_image_path")
    if _has(path) and str(path).startswith("/api/v1/catalogue-browser/reference-image?"):
        return SHOWN
    if row.get("product_type") == "COMIC":
        return UNKNOWN          # covers are chosen per request (publisher or Open Library)
    return NONE


def stable_rank_sort(rows: list[dict], ranks=None) -> list[dict]:
    """Rows grouped by picture state; each group keeps the order it had (Python sort is stable)."""
    ranks = ranks or {}
    return sorted(rows, key=lambda row: ranks.get(row.get("key"), row_rank(row)))


# --- File-stored catalogues ------------------------------------------------------------------------

FOOTBALL_COPIES_SQL = """-- BROWSE_PICTURE_FIRST_FOOTBALL_COPIES: verified stored copies of these cards' checklist pictures
select m.provider_id from tcg.reference_image_mirrors m
where (m.provider,m.system_code,m.language)=('sportscardchecklist','SPORTS_CARDS','English')
  and m.provider_id=any($1::text[]) and m.status='VERIFIED'"""


def _file_rank(record: dict, pictured) -> int:
    from .r2_first_service import lorcast_image, scryfall_image
    system, provider = record.get("system_code"), record.get("provider")
    if (system, provider) == ("MAGIC_THE_GATHERING", "mtgjson"):
        return SHOWN if scryfall_image(record) else NONE
    if (system, provider) == ("DISNEY_LORCANA", "lorcast"):
        return SHOWN if lorcast_image(record) else NONE
    if (system, provider) == ("YUGIOH", "ygoprodeck"):
        if pictured is None:
            return UNKNOWN
        return SHOWN if record.get("provider_id") in pictured else NONE
    if (system, provider) == FOOTBALL:
        return UNKNOWN          # raised to SHOWN below when a verified copy is held
    if not isinstance(system, str) or not isinstance(provider, str):
        return UNKNOWN
    return NONE


async def _yugioh_pictured(records) -> frozenset | None:
    if not any((r.get("system_code"), r.get("provider")) == ("YUGIOH", "ygoprodeck") for r in records):
        return frozenset()
    try:
        from .yugioh_pictures import pictured_printings
        return await pictured_printings()
    except Exception as exc:   # unknown is ranked between, never as "no picture"
        log.warning("BROWSE_PICTURE_FIRST_YUGIOH_UNKNOWN type=%s", type(exc).__name__)
        return None


async def football_copies(connection, provider_ids) -> set[str]:
    """provider_ids (``sportscardchecklist:<checklist id>``) with a verified stored copy. Unknown: none."""
    wanted = sorted({str(p) for p in provider_ids if p})
    if not wanted:
        return set()
    try:
        async with connection.transaction():
            rows = await connection.fetch(FOOTBALL_COPIES_SQL, wanted)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning("BROWSE_PICTURE_FIRST_FOOTBALL_UNKNOWN type=%s", type(exc).__name__)
        return set()
    return {row["provider_id"] for row in rows}


def football_copy_id(record: dict) -> str | None:
    """The stored copy's provider_id: the checklist row's own (``sportscardchecklist:<id>``)."""
    value = str(record.get("provider_id") or "")
    return value if re.fullmatch(r"sportscardchecklist:[1-9][0-9]{0,11}", value) else None


async def file_ranks(connection, records: dict) -> dict:
    """{key: picture state} for file records ``{key: record}`` (a record may be None: unknown)."""
    present = [r for r in records.values() if isinstance(r, dict)]
    pictured = await _yugioh_pictured(present)
    football = {key: football_copy_id(r) for key, r in records.items()
                if isinstance(r, dict) and (r.get("system_code"), r.get("provider")) == FOOTBALL}
    held = await football_copies(connection, [v for v in football.values() if v]) if football else set()
    ranks = {}
    for key, record in records.items():
        if not isinstance(record, dict):
            ranks[key] = UNKNOWN
        elif key in football:
            ranks[key] = SHOWN if football[key] in held else UNKNOWN
        else:
            ranks[key] = _file_rank(record, pictured)
    return ranks


async def mark_football_copies(connection, rows) -> None:
    """``picture_copy_held`` on football file rows whose checklist picture copy is held (for row_rank)."""
    football = {id(row): football_copy_id(row) for row in rows
                if (row.get("system_code"), row.get("provider")) == FOOTBALL}
    if not football:
        return
    held = await football_copies(connection, [v for v in football.values() if v])
    for row in rows:
        if id(row) in football:
            row["picture_copy_held"] = football[id(row)] in held
