"""Where a collector or seller sees a Drop Rate estimate (owner decisions of 19 Dec 2026).

The estimate engine (``drop_rate_estimates.py``) stores a modelled price for a library printing
with no observed price. This module adds it, as the separate object ``drop_rate_estimate``
(``is_estimate: true``, ``use: DISPLAY_ONLY_NOT_A_MARKET_PRICE``), to the read paths that show a
printing's catalogue price, and only where that row has no observed price:

* catalogue browse and its details sheet (``drop_rate_estimates.add_drop_rate_estimates``);
* the scan result's suggestions (``add_to_scan_candidates``, from ``recognition._run_payload``);
* a collection or inventory row's reference value (``add_to_inventory_items``): display only. The
  stock valuation fields (``market_value_minor``, ``reference_value``) are never touched, so the
  collection totals, stock Market Value, coverage and every sell/quick-sell prefill read exactly
  what they read before;
* the public card pages and set guides' card lists (``add_to_page_cards``), behind a second switch,
  ``TCG_DROP_RATE_ESTIMATES_PUBLIC_PAGES_ENABLED`` (default off). Nothing here writes to Shopify:
  the nightly card-pages job does, when it runs and its own switch is on.

Owner decision (19 Dec 2026): collectors and sellers see the figure exactly as any other price
("£0.42"); the estimate/observed difference stays in this payload, the database and founder
screens. All of it is behind ``TCG_DROP_RATE_ESTIMATES_DISPLAY_ENABLED``: off, every response is
exactly what it was. One read per page; a missing table or a failed read leaves the page as it was.

Never read by: store prices, Shopify/eBay/Whatnot listings, settlements, payouts, totals, coverage,
value sorting, sell or quick-sell prefill, or another estimate's peers.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime, timezone
from typing import Any, Callable, Iterable

from .drop_rate_estimates import display_enabled, payload

log = logging.getLogger(__name__)

FIELD = "drop_rate_estimate"
PUBLIC_PAGES_SETTING = "TCG_DROP_RATE_ESTIMATES_PUBLIC_PAGES_ENABLED"
_ON = {"1", "true", "yes", "on"}

# One statement per page. $1: exact library printings; $2: catalogue cards, each resolved through
# its ONE verified base printing mapping in the same language (two or more verified printings, a
# variant mapping or a language mismatch: no estimate). $3: now (expired estimates are never read).
READ_SQL = """
with wanted as (
  select x->>'provider' as provider, x->>'system_code' as system_code,
         x->>'language' as language, x->>'provider_id' as provider_id
    from jsonb_array_elements($1::jsonb) x
), linked as (
  select p.id as catalogue_id, m.source_provider as provider, m.system_code,
         m.provider_language as language, m.provider_id
    from tcg.catalogue_products p
    join tcg.provider_catalogue_mappings m
      on m.catalogue_id = p.id and m.provider_entity_type = 'CARD_PRINTING'
     and m.match_status = 'VERIFIED' and m.provider_variant_key = '' and m.provider_language = p.language
   where p.id = any($2::uuid[]) and p.product_type = 'CARD'
     and not exists (select 1 from tcg.provider_catalogue_mappings o
                      where o.catalogue_id = p.id and o.provider_entity_type = 'CARD_PRINTING'
                        and o.match_status = 'VERIFIED' and o.id <> m.id)
)
select null::uuid as catalogue_id, e.provider, e.system_code, e.language, e.provider_id,
       e.estimate_minor, e.low_minor, e.high_minor, e.method, e.evidence_class, e.confidence,
       e.sample_size, e.evidence_at, e.computed_at, e.model_version
  from tcg.drop_rate_price_estimates e
  join wanted w using (provider, system_code, language, provider_id)
 where e.expires_at > $3
union all
select l.catalogue_id, e.provider, e.system_code, e.language, e.provider_id,
       e.estimate_minor, e.low_minor, e.high_minor, e.method, e.evidence_class, e.confidence,
       e.sample_size, e.evidence_at, e.computed_at, e.model_version
  from linked l
  join tcg.drop_rate_price_estimates e using (provider, system_code, language, provider_id)
 where e.expires_at > $3
"""


def public_pages_enabled() -> bool:
    return (display_enabled()
            and os.getenv(PUBLIC_PAGES_SETTING, "false").strip().lower() in _ON)


def _text(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def printing(provider: Any, system_code: Any, language: Any, provider_id: Any) -> tuple | None:
    parts = tuple(_text(v) for v in (provider, system_code, language, provider_id))
    return ("p", parts) if all(parts) else None


def catalogue(catalogue_id: Any) -> tuple | None:
    text = _text(str(catalogue_id)) if catalogue_id is not None else None
    return ("c", text.lower()) if text else None


def _json(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


async def read(connection, keys: Iterable[tuple], *, now: datetime) -> dict[tuple, dict] | None:
    """Stored, unexpired estimates by key; None when the read fails (the caller changes nothing)."""
    keys = set(keys)
    printings = sorted(k[1] for k in keys if k[0] == "p")
    catalogue_ids = sorted(k[1] for k in keys if k[0] == "c")
    if not printings and not catalogue_ids:
        return {}
    wanted = json.dumps([dict(zip(("provider", "system_code", "language", "provider_id"), p)) for p in printings])
    try:
        async with connection.transaction():   # own savepoint: a missing table never poisons the page
            rows = await connection.fetch(READ_SQL, wanted, catalogue_ids, now)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - fail closed: the page loads as it was
        log.error("DROP_RATE_ESTIMATES_READ_FAILED type=%s", type(exc).__name__)
        return None
    found: dict[tuple, dict] = {}
    for row in rows:
        row = dict(row)
        key = (catalogue(row["catalogue_id"]) if row.get("catalogue_id") is not None
               else printing(row.get("provider"), row.get("system_code"), row.get("language"), row.get("provider_id")))
        if key is None:
            continue
        if key in found:          # the same card twice: ambiguous, shown blank
            found[key] = {}
            continue
        found[key] = row
    return found


async def attach(connection, rows: list, select: Callable[[dict], tuple | None], *,
                 now: datetime | None = None) -> list:
    """Add ``drop_rate_estimate`` to each row ``select`` names. Off or failing: ``rows`` unchanged.

    Rows that get an estimate are dicts changed in place (other fields untouched); the same list is
    returned so callers that keep their own reference see the change.
    """
    if not display_enabled() or not rows:
        return rows
    picks = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        try:
            key = select(row)
        except (TypeError, ValueError, AttributeError, KeyError):
            key = None
        if key:
            picks.append((index, key))
    if not picks:
        return rows
    found = await read(connection, (key for _, key in picks), now=now or datetime.now(timezone.utc))
    if not found:
        return rows
    for index, key in picks:
        shown = payload(found.get(key) or {})
        if shown:
            rows[index][FIELD] = shown
    return rows


def _positive(value: Any) -> bool:
    return type(value) in (int, float) and value > 0


# --- scan result ----------------------------------------------------------------------------------

def scan_candidate_key(candidate: dict) -> tuple | None:
    """A raw card suggestion with nothing to show: its exact library printing, else its catalogue card."""
    if (candidate.get("hard_rejected") or _positive(candidate.get("market_value_minor"))
            or candidate.get("market_value_minor") is not None or candidate.get("shared_price")):
        return None
    snapshot = _json(candidate.get("candidate_snapshot")) or {}
    if not isinstance(snapshot, dict) or snapshot.get("product_type", "CARD") != "CARD":
        return None
    if snapshot.get("grading_company") or snapshot.get("grade") or snapshot.get("seal_status"):
        return None
    reference = _json(candidate.get("reference_selection"))
    if isinstance(reference, dict):
        key = printing(reference.get("provider"), reference.get("system_code"),
                       reference.get("language"), reference.get("provider_id"))
        if key:
            return key
    return catalogue(candidate.get("catalogue_id"))


async def add_to_scan_candidates(connection, candidates: list, *, now: datetime | None = None) -> list:
    return await attach(connection, candidates, scan_candidate_key, now=now)


# --- collection and inventory rows ----------------------------------------------------------------

_SHOWN_STATUSES = {"AVAILABLE", "REFERENCE_ESTIMATE", "CATALOGUE_GUIDE", "STALE", "NEEDS_DETAILS"}


def inventory_item_key(item: dict) -> tuple | None:
    """A raw card whose reference value shows nothing. Graded, sealed, books and others: never."""
    if item.get("product_type") != "CARD" or item.get("grading_company") or item.get("grade") \
            or item.get("seal_status") or _positive(item.get("market_value_minor")):
        return None
    for field in ("reference_value", "catalogue_reference"):
        reference = item.get(field)
        if isinstance(reference, dict) and (reference.get("status") in _SHOWN_STATUSES
                                            or _positive(reference.get("market_value_minor"))
                                            or _positive(reference.get("last_known_minor"))):
            return None
    return catalogue(item.get("catalogue_id"))


async def add_to_inventory_items(connection, items: list, *, now: datetime | None = None) -> list:
    return await attach(connection, items, inventory_item_key, now=now)


# --- public card pages and set guides -------------------------------------------------------------

def page_card_key(card: dict) -> tuple | None:
    if _positive((card.get("price") or {}).get("market_value_minor")):
        return None
    return printing(card.get("provider"), card.get("system_code"), card.get("language"), card.get("provider_id"))


async def add_to_page_cards(connection, cards: list, *, now: datetime | None = None) -> list:
    """Public pages only with their own switch on; the page's own price and counts are untouched."""
    if not public_pages_enabled():
        return cards
    return await attach(connection, cards, page_card_key, now=now)


def page_amount(card: dict) -> int | None:
    """The figure a public page may print for a card with no price: a valid estimate, else None."""
    if not public_pages_enabled() or _positive((card.get("price") or {}).get("market_value_minor")):
        return None
    shown = card.get(FIELD)
    if not isinstance(shown, dict) or shown.get("is_estimate") is not True:
        return None
    amount = shown.get("estimate_minor")
    return amount if type(amount) is int and 0 < amount < 5000 else None
