"""Re-apply only the SEO title/description to already-published Shopify products.

The Google & YouTube channel sends each product's SEO title and SEO
description to Google. When the deterministic plan in
``shopify_completeness`` changes that text, live products keep the old text
until something rewrites it. The full publication and linked-draft paths
would also rewrite status, price, collections, media and publication, so
this module does one narrow thing:

* reads every non-test PUBLISHED Shopify link (read-only database session),
  building each item exactly as ``tcg.shopify_publication_context`` does;
* groups links by Shopify product (pooled offers share one product; every
  member must produce the same text, otherwise the product is skipped);
* re-reads the live product and checks it is still the linked product
  (ACTIVE, one variant, the linked SKU) before doing anything;
* in dry-run mode reports what would change and writes nothing;
* with ``apply=True`` sends ``productUpdate`` with ``seo`` only, re-reads the
  product and checks the SEO text now matches and that title, description,
  status, handle, tags, price, stock, SKU and media did not change.

It never publishes, unpublishes, changes status, prices, stock, media or
collections, and never touches the database. A product whose live text
already matches is left alone, so running it twice changes nothing the
second time. The run stops at the first product whose read-back does not
match (for example if Shopify shortened a title), so one bad write cannot
repeat across the catalogue.

Pacing: a short pause between products (``pause_seconds``), and each Shopify
call that fails with a retryable error (HTTP 429 throttle, GraphQL THROTTLED
answered with HTTP 200, 5xx, timeout, as ``ShopifyApiError.retryable``
reports) is retried a few times with growing waits. For a GraphQL throttle
the wait is the one Shopify's ``throttleStatus`` implies (1 s to 30 s) when
it is given. A product whose calls still fail counts as one ERROR; three products
in a row with errors stop the run. Every call it retries is a read or the
same SEO-only write, so repeating one is safe.

Founder routes (``shopify_one_off_jobs``) call the same function with three
optional extras that the command-line script leaves unset: ``only_product_gids``
(apply to exactly these products), ``deadline`` (no new product is started, and
no retry wait is begun, past it; a product already written is still reported,
never silently dropped) and ``on_written`` (called after each product whose
SEO text was sent, so the route can write its audit row straight away).
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from typing import Any, Awaitable, Callable, Collection, Iterable, Mapping

from .listing_names import LIBRARY_SQL as LIBRARY_COLUMN
from .shopify_client import ShopifyApiError
from .shopify_completeness import (
    RAW_COPY_NOTE,
    RAW_PICTURE_NOTE,
    SEALED_NOTE,
    SINGLE_COPY_NOTE,
    _description_tokens,
    google_condition,
    product_description_html,
    product_handle,
    product_title,
    seo_description,
    seo_title,
)
from .shopify_pooling import pooled_product_description_html
from .shopify_sealed_pooling import pooled_sealed_description_html


logger = logging.getLogger(__name__)

# Identical item shape to tcg.shopify_publication_context: inventory columns
# overlaid with the canonical catalogue product's identity fields.
CANDIDATES_SQL = """
select
    sil.shopify_product_gid,
    sil.id as link_id,
    sil.owner_id as link_owner_id,
    sil.sku as link_sku,
    sil.listing_key,
    to_jsonb(i) || jsonb_build_object(
        'product_type', p.product_type,
        'game', p.game,
        'name', p.name,
        'set_name', p.set_name,
        'card_number', p.card_number,
        'variant', p.variant,
        'rarity', p.rarity,
        'catalogue_language', p.language,
        'library', """ + LIBRARY_COLUMN + """
    ) as item
from tcg.shopify_inventory_links sil
join tcg.inventory_items i on i.id = sil.inventory_id
join tcg.catalogue_products p on p.id = i.catalogue_id
where sil.sync_state = 'PUBLISHED'
  and not sil.test_mode
  and sil.shopify_product_gid is not null
order by sil.shopify_product_gid, i.inventory_code
"""

MAX_CONSECUTIVE_ERRORS = 3
# Shopify's GraphQL Admin API refills its cost bucket continuously; a short
# pause between products keeps a ~500-product run well under it.
DEFAULT_PAUSE_SECONDS = 0.5
MAX_RETRIES = 3
RETRY_BASE_SECONDS = 2.0
THROTTLE_BASE_SECONDS = 5.0
THROTTLE_MIN_SECONDS = 1.0
RETRY_MAX_SECONDS = 30.0

Sleep = Callable[[float], Awaitable[Any]]
Clock = Callable[[], float]
OnWritten = Callable[[Mapping[str, Any], Mapping[str, Any]], Awaitable[Any]]

TIME_BUDGET = "TIME_BUDGET"


class TimeBudgetReached(Exception):
    """A retry wait would run past the caller's deadline; the wait was not begun."""

    def __init__(self, error: ShopifyApiError):
        super().__init__(str(error))
        self.error = error


def _text(value: object) -> str:
    return " ".join(str(value or "").split())


def _item(value: object) -> dict[str, Any]:
    # asyncpg returns jsonb as text unless a codec is registered.
    parsed = json.loads(value) if isinstance(value, (str, bytes)) else value
    if not isinstance(parsed, Mapping):
        raise ValueError("Shopify link item is not a JSON object")
    return dict(parsed)


def desired_seo(item: Mapping[str, Any]) -> dict[str, str]:
    return {"title": seo_title(item), "description": seo_description(item)}


SEO = "seo"
# Plan 30 (12 Dec 2026): heading, description, SEO text, readable address
# (Shopify keeps a 301 from the old one) and Google condition.
LISTING = "listing"
# 30 Dec 2026: the product description and nothing else.
DESCRIPTION = "description"
SCOPES = (SEO, LISTING, DESCRIPTION)
CLOSING_TEXT_CHARS = 200
CLOSING_NOTES = (SINGLE_COPY_NOTE, RAW_PICTURE_NOTE, RAW_COPY_NOTE, SEALED_NOTE)


def desired_listing(item: Mapping[str, Any]) -> dict[str, Any]:
    """Everything a listing-scope re-sync writes, except the per-copy address."""

    return {
        "title": product_title(item),
        "descriptionHtml": product_description_html(item),
        "seo": desired_seo(item),
        "googleCondition": google_condition(item),
    }


def description_text(html: object) -> str:
    """The description as a buyer reads it, without tags."""

    return " ".join(token[1] for token in _description_tokens(html) if token[0] == "text")


def _description_summary(html: object) -> dict[str, str]:
    return {"closing_text": description_text(html)[-CLOSING_TEXT_CHARS:]}


def _without_closing_notes(html: object) -> str:
    text = description_text(html)
    for note in CLOSING_NOTES:
        text = text.replace(note, "")
    return _text(text)


def _pooling_recognises(html: object) -> bool:
    for convert in (pooled_product_description_html, pooled_sealed_description_html):
        try:
            convert(str(html or ""))
        except ValueError:
            continue
        return True
    return False


def group_products(rows: Iterable[Mapping[str, Any]], *, scope: str = SEO) -> list[dict[str, Any]]:
    """One entry per Shopify product with its single agreed SEO text.

    A product is BLOCKED (never written) when its linked copies disagree on
    the SEO text or on the SKU the remote variant should carry. With
    ``scope="listing"`` they must also agree on title, description and Google
    condition; the address is chosen per product at write time (the copy
    whose inventory id the live product carries), so pooled copies may differ.
    With ``scope="description"`` they must agree on the description only.
    """

    if scope not in SCOPES:
        raise ValueError(f"scope must be one of {SCOPES}")

    grouped: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(str(row["shopify_product_gid"]), []).append(row)

    products: list[dict[str, Any]] = []
    for product_gid, members in grouped.items():
        items = [_item(member["item"]) for member in members]
        seo_options = {tuple(desired_seo(item).items()) for item in items}
        skus = {_text(member.get("link_sku")) for member in members}
        entry: dict[str, Any] = {
            "product_gid": product_gid,
            "inventory_codes": [_text(item.get("inventory_code")) for item in items],
            "copies": len(members),
            "links": [
                {
                    "link_id": member.get("link_id"),
                    "owner_id": member.get("link_owner_id") or item.get("owner_id"),
                    "inventory_id": item.get("id"),
                }
                for member, item in zip(members, items)
            ],
            "pooled": any(
                _text(member.get("listing_key")).startswith("shopify-pool:")
                for member in members
            ),
        }
        listing_options = (
            {json.dumps(desired_listing(item), sort_keys=True) for item in items}
            if scope == LISTING else set()
        )
        descriptions = (
            {product_description_html(item) for item in items} if scope == DESCRIPTION else set()
        )
        if scope == DESCRIPTION:
            disagree = len(descriptions) != 1
        else:
            disagree = len(seo_options) != 1 or (scope == LISTING and len(listing_options) != 1)
        if disagree:
            entry["blocked"] = "COPIES_DISAGREE_ON_TEXT"
        elif len(skus) != 1 or not next(iter(skus)):
            entry["blocked"] = "COPIES_DISAGREE_ON_SKU"
        else:
            entry["sku"] = next(iter(skus))
            if scope == DESCRIPTION:
                entry["descriptionHtml"] = next(iter(descriptions))
            else:
                entry["seo"] = dict(next(iter(seo_options)))
            if scope == LISTING:
                entry["listing"] = json.loads(next(iter(listing_options)))
                # A single listing's drop_rate.inventory_id holds the INV code;
                # a pooled listing's holds the anchor copy's inventory id (UUID).
                entry["handles"] = {}
                for item in items:
                    handle = product_handle(item)
                    for key in (_text(item.get("inventory_code")), _text(item.get("id")).casefold()):
                        if key:
                            entry["handles"][key] = handle
                entry["catalogue_ids"] = sorted(
                    {_text(item.get("catalogue_id")) for item in items if _text(item.get("catalogue_id"))}
                )
        products.append(entry)
    return products


def _variant(snapshot: Mapping[str, Any]) -> Mapping[str, Any] | None:
    variants = snapshot.get("variants")
    nodes = variants.get("nodes") if isinstance(variants, Mapping) else None
    if isinstance(nodes, list) and len(nodes) == 1 and isinstance(nodes[0], Mapping):
        return nodes[0]
    return None


def remote_identity_problem(
    snapshot: Mapping[str, Any], *, product_gid: str, sku: str
) -> str | None:
    """Fail closed unless the live product is still the linked, live product."""

    if _text(snapshot.get("id")) != product_gid:
        return "REMOTE_PRODUCT_ID_DIFFERS"
    if _text(snapshot.get("status")) != "ACTIVE":
        return "REMOTE_NOT_ACTIVE"
    variant = _variant(snapshot)
    if variant is None:
        return "REMOTE_NOT_ONE_VARIANT"
    inventory_item = variant.get("inventoryItem")
    remote_sku = _text(inventory_item.get("sku")) if isinstance(inventory_item, Mapping) else ""
    if remote_sku != sku:
        return "REMOTE_SKU_DIFFERS"
    return None


def remote_seo(snapshot: Mapping[str, Any]) -> dict[str, str]:
    seo = snapshot.get("seo")
    seo = seo if isinstance(seo, Mapping) else {}
    return {"title": _text(seo.get("title")), "description": _text(seo.get("description"))}


def _remote_inventory_id(snapshot: Mapping[str, Any]) -> str:
    metafields = snapshot.get("metafields")
    nodes = metafields.get("nodes") if isinstance(metafields, Mapping) else None
    for node in nodes or []:
        if isinstance(node, Mapping) and _text(node.get("key")) == "inventory_id":
            return _text(node.get("value"))
    return ""


def remote_listing(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    google = snapshot.get("googleCondition")
    return {
        "title": _text(snapshot.get("title")),
        "description": _description_tokens(snapshot.get("descriptionHtml")),
        "seo": remote_seo(snapshot),
        "handle": _text(snapshot.get("handle")),
        "googleCondition": _text(google.get("value")) if isinstance(google, Mapping) else "",
    }


def wanted_listing(product: Mapping[str, Any], handle: str) -> dict[str, Any]:
    listing = product["listing"]
    return {
        "title": _text(listing["title"]),
        "description": _description_tokens(listing["descriptionHtml"]),
        "seo": {key: _text(value) for key, value in listing["seo"].items()},
        "handle": handle,
        "googleCondition": listing["googleCondition"],
    }


def _listing_summary(listing: Mapping[str, Any]) -> dict[str, Any]:
    return {"title": listing["title"], "handle": listing["handle"], "seo": listing["seo"],
            "googleCondition": listing["googleCondition"]}


# Fields a listing-scope write is meant to change; every other guarded field
# must read back exactly as it was.
LISTING_FIELDS = ("title", "descriptionHtml", "handle")


def guarded_fields(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """Everything an SEO-only update must leave exactly as it was."""

    variant = _variant(snapshot) or {}
    inventory_item = variant.get("inventoryItem")
    inventory_item = inventory_item if isinstance(inventory_item, Mapping) else {}
    media = snapshot.get("media")
    media_nodes = media.get("nodes") if isinstance(media, Mapping) else None
    collections = snapshot.get("collections")
    collection_nodes = collections.get("nodes") if isinstance(collections, Mapping) else None
    return {
        "title": snapshot.get("title"),
        "descriptionHtml": snapshot.get("descriptionHtml"),
        "handle": snapshot.get("handle"),
        "status": snapshot.get("status"),
        "vendor": snapshot.get("vendor"),
        "productType": snapshot.get("productType"),
        "tags": sorted(_text(tag) for tag in snapshot.get("tags") or []),
        "templateSuffix": snapshot.get("templateSuffix"),
        "variant_id": variant.get("id"),
        "price": variant.get("price"),
        "inventoryQuantity": variant.get("inventoryQuantity"),
        "inventoryPolicy": variant.get("inventoryPolicy"),
        "sku": inventory_item.get("sku"),
        "media": sorted(
            _text(node.get("id")) for node in media_nodes or [] if isinstance(node, Mapping)
        ),
        "collections": sorted(
            _text(node.get("id")) for node in collection_nodes or [] if isinstance(node, Mapping)
        ),
    }


def _is_throttle(exc: ShopifyApiError) -> bool:
    return exc.status_code == 429 or getattr(exc, "code", None) == "THROTTLED"


def _retry_wait(exc: ShopifyApiError, attempt: int) -> float:
    suggested = getattr(exc, "retry_after_seconds", None)
    if (
        _is_throttle(exc)
        and isinstance(suggested, (int, float))
        and not isinstance(suggested, bool)
        and math.isfinite(suggested)
    ):
        # Shopify said how long its cost bucket needs; wait that long, never
        # less than the floor and never more than the ceiling.
        return min(RETRY_MAX_SECONDS, max(THROTTLE_MIN_SECONDS, float(suggested)))
    base = THROTTLE_BASE_SECONDS if _is_throttle(exc) else RETRY_BASE_SECONDS
    return min(RETRY_MAX_SECONDS, base * (2 ** attempt))


async def _call(
    make_call: Callable[[], Awaitable[Any]],
    *,
    sleep: Sleep,
    product_gid: str,
    max_retries: int,
    deadline: float | None = None,
    clock: Clock = time.monotonic,
) -> Any:
    """Run one Shopify call, retrying only errors Shopify marks retryable."""

    attempt = 0
    while True:
        try:
            return await make_call()
        except ShopifyApiError as exc:
            if not exc.retryable or attempt >= max_retries:
                raise
            wait = _retry_wait(exc, attempt)
            if deadline is not None and clock() + wait > deadline:
                raise TimeBudgetReached(exc) from exc
            logger.warning(
                "SHOPIFY_SEO_RESYNC_RETRY product=%s status=%s code=%s attempt=%s wait=%.1fs",
                product_gid, exc.status_code, getattr(exc, "code", None), attempt + 1, wait,
            )
            attempt += 1
            await sleep(wait)


async def resync_seo_text(
    products: list[dict[str, Any]],
    *,
    client: Any,
    apply: bool,
    limit: int | None = None,
    only_product_gid: str | None = None,
    pause_seconds: float = DEFAULT_PAUSE_SECONDS,
    max_retries: int = MAX_RETRIES,
    sleep: Sleep = asyncio.sleep,
    only_product_gids: Collection[str] | None = None,
    deadline: float | None = None,
    clock: Clock = time.monotonic,
    on_written: OnWritten | None = None,
    scope: str = SEO,
) -> dict[str, Any]:
    """Compare (and with ``apply`` rewrite) live SEO text, product by product.

    ``scope="listing"`` (products grouped with the same scope) also rewrites
    title, description, address (with Shopify's redirect from the old one)
    and the Google condition, and reads all of them back.

    ``scope="description"`` sends ``descriptionHtml`` only; every other field,
    SEO text and the Google condition included, must read back unchanged. A
    live description that pooling still recognises is never replaced by one it
    does not (``POOLING_NEEDS_CURRENT_DESCRIPTION``), because the shared
    listing could then no longer be joined or re-joined.
    """

    if scope not in SCOPES:
        raise ValueError(f"scope must be one of {SCOPES}")
    if limit is not None and limit < 1:
        raise ValueError("limit must be at least 1")
    if pause_seconds < 0 or pause_seconds > 60:
        raise ValueError("pause_seconds must be between 0 and 60")
    if max_retries < 0 or max_retries > 5:
        raise ValueError("max_retries must be between 0 and 5")
    selected = [
        product for product in products
        if not only_product_gid or product["product_gid"] == only_product_gid
    ]
    if only_product_gid and not selected:
        raise ValueError("That Shopify product is not a published Drop Rate listing")
    if only_product_gids is not None:
        wanted_gids = set(only_product_gids)
        selected = [product for product in selected if product["product_gid"] in wanted_gids]
        missing = wanted_gids - {product["product_gid"] for product in selected}
        if missing:
            raise ValueError(
                "Not published Drop Rate listings: " + ", ".join(sorted(missing))
            )

    results: list[dict[str, Any]] = []
    writes = 0
    consecutive_errors = 0
    stopped: str | None = None
    contacted = False
    out_of_time = False
    for product in selected:
        base = {
            "product_gid": product["product_gid"],
            "inventory_codes": product["inventory_codes"],
            "pooled": product["pooled"],
        }
        if product.get("blocked"):
            results.append({**base, "status": "SKIPPED", "reason": product["blocked"]})
            continue
        if limit is not None and writes >= limit:
            results.append({**base, "status": "NOT_REACHED"})
            continue
        if out_of_time or (deadline is not None and clock() >= deadline):
            out_of_time = True
            results.append({**base, "status": "NOT_REACHED", "reason": TIME_BUDGET})
            continue
        gid = product["product_gid"]

        async def call(make_call: Callable[[], Awaitable[Any]]) -> Any:
            return await _call(make_call, sleep=sleep, product_gid=gid, max_retries=max_retries,
                               deadline=deadline, clock=clock)

        if contacted and pause_seconds:
            await sleep(pause_seconds)
        contacted = True
        sent = False
        try:
            before = await call(lambda: client.get_product_snapshot(gid))
            problem = remote_identity_problem(
                before, product_gid=product["product_gid"], sku=product["sku"]
            )
            if problem:
                results.append({**base, "status": "SKIPPED", "reason": problem})
                consecutive_errors = 0
                continue
            if scope == LISTING:
                remote_id = _remote_inventory_id(before)
                handle = product["handles"].get(remote_id) or product["handles"].get(remote_id.casefold())
                if not handle:
                    results.append({**base, "status": "SKIPPED", "reason": "REMOTE_INVENTORY_ID_NOT_LINKED"})
                    consecutive_errors = 0
                    continue
                current = remote_listing(before)
                wanted = wanted_listing(product, handle)
                payload: dict[str, Any] = {
                    "title": product["listing"]["title"],
                    "descriptionHtml": product["listing"]["descriptionHtml"],
                    "seo": dict(product["listing"]["seo"]),
                    "handle": handle,
                    "metafields": [{
                        "namespace": "mm-google-shopping", "key": "condition",
                        "type": "single_line_text_field", "value": product["listing"]["googleCondition"],
                    }],
                }
                if current["handle"] != handle:
                    payload["redirectNewHandle"] = True
                summary_before, summary_after = _listing_summary(current), _listing_summary(wanted)
            elif scope == DESCRIPTION:
                live_html, new_html = before.get("descriptionHtml"), product["descriptionHtml"]
                current, wanted = _description_tokens(live_html), _description_tokens(new_html)
                if current != wanted and _pooling_recognises(live_html) and not _pooling_recognises(new_html):
                    results.append({**base, "status": "SKIPPED", "reason": "POOLING_NEEDS_CURRENT_DESCRIPTION"})
                    consecutive_errors = 0
                    continue
                payload = {"descriptionHtml": new_html}
                summary_before = _description_summary(live_html)
                summary_after = _description_summary(new_html)
            else:
                current = remote_seo(before)
                wanted = {key: _text(value) for key, value in product["seo"].items()}
                payload = {"seo": dict(product["seo"])}
                summary_before, summary_after = current, wanted
            if current == wanted:
                results.append({**base, "status": "UNCHANGED"})
                consecutive_errors = 0
                continue
            change = {**base, "before": summary_before, "after": summary_after}
            if scope == DESCRIPTION:
                # True: more than the closing sentences would change (for example
                # the card's name), while the title keeps its live wording.
                change["facts_change"] = (
                    _without_closing_notes(live_html) != _without_closing_notes(new_html)
                )
            if not apply:
                results.append({**change, "status": "WOULD_UPDATE"})
                writes += 1
                consecutive_errors = 0
                continue

            sent = True
            await call(lambda: client.update_product(product_id=gid, product=payload))
            writes += 1
            after = await call(lambda: client.get_product_snapshot(gid))
        except TimeBudgetReached as exc:
            out_of_time = True
            if not sent:
                results.append({**base, "status": "NOT_REACHED", "reason": TIME_BUDGET})
                continue
            # The write may have landed but was not read back: stop, as for a
            # mismatch, and let a fresh report show the product's real state.
            result = {**change, "status": "ERROR", "reason": "TIME_BUDGET_BEFORE_READ_BACK",
                      "retryable": True, "status_code": exc.error.status_code}
            results.append(result)
            if on_written is not None:
                await on_written(product, result)
            stopped = "TIME_BUDGET_BEFORE_READ_BACK"
            break
        except ShopifyApiError as exc:
            consecutive_errors += 1
            logger.warning(
                "SHOPIFY_SEO_RESYNC_ERROR product=%s retryable=%s",
                product["product_gid"], exc.retryable,
            )
            result = {
                **base, "status": "ERROR", "retryable": bool(exc.retryable),
                "status_code": exc.status_code,
            }
            if sent:
                result.update(before=change["before"], after=change["after"], write_sent=True)
            results.append(result)
            if sent and on_written is not None:
                await on_written(product, result)
            if consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
                stopped = "SHOPIFY_ERRORS_IN_A_ROW"
                break
            continue

        consecutive_errors = 0
        mismatched = []
        if scope == LISTING:
            read_back = remote_listing(after)
            mismatched.extend(key for key in wanted if read_back[key] != wanted[key])
            read_back_summary: Any = _listing_summary(read_back)
            allowed = set(LISTING_FIELDS)
        elif scope == DESCRIPTION:
            if _description_tokens(after.get("descriptionHtml")) != wanted:
                mismatched.append("description")
            if remote_seo(after) != remote_seo(before):
                mismatched.append("seo")
            if remote_listing(after)["googleCondition"] != remote_listing(before)["googleCondition"]:
                mismatched.append("googleCondition")
            read_back_summary = _description_summary(after.get("descriptionHtml"))
            allowed = {"descriptionHtml"}
        else:
            if remote_seo(after) != wanted:
                mismatched.append("seo")
            read_back_summary = remote_seo(after)
            allowed = set()
        before_fields, after_fields = guarded_fields(before), guarded_fields(after)
        mismatched.extend(
            key for key in before_fields
            if key not in allowed and before_fields[key] != after_fields[key]
        )
        if mismatched:
            result = {
                **change, "status": "MISMATCH", "fields": mismatched,
                "read_back": read_back_summary,
            }
            results.append(result)
            if on_written is not None:
                await on_written(product, result)
            stopped = "READ_BACK_MISMATCH"
            break
        result = {**change, "status": "UPDATED"}
        results.append(result)
        if on_written is not None:
            await on_written(product, result)

    counts: dict[str, int] = {}
    for result in results:
        counts[result["status"]] = counts.get(result["status"], 0) + 1
    return {
        "mode": "APPLY" if apply else "DRY_RUN",
        "products_considered": len(selected),
        "counts": counts,
        "stopped": stopped,
        "time_budget_reached": out_of_time,
        "results": results,
    }
