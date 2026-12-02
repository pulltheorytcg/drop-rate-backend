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
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from typing import Any, Awaitable, Callable, Iterable, Mapping

from .shopify_client import ShopifyApiError
from .shopify_completeness import seo_description, seo_title


logger = logging.getLogger(__name__)

# Identical item shape to tcg.shopify_publication_context: inventory columns
# overlaid with the canonical catalogue product's identity fields.
CANDIDATES_SQL = """
select
    sil.shopify_product_gid,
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
        'catalogue_language', p.language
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


def group_products(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """One entry per Shopify product with its single agreed SEO text.

    A product is BLOCKED (never written) when its linked copies disagree on
    the SEO text or on the SKU the remote variant should carry.
    """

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
            "pooled": any(
                _text(member.get("listing_key")).startswith("shopify-pool:")
                for member in members
            ),
        }
        if len(seo_options) != 1:
            entry["blocked"] = "COPIES_DISAGREE_ON_TEXT"
        elif len(skus) != 1 or not next(iter(skus)):
            entry["blocked"] = "COPIES_DISAGREE_ON_SKU"
        else:
            entry["seo"] = dict(next(iter(seo_options)))
            entry["sku"] = next(iter(skus))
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
    """Run one Shopify call, retrying only errors Shopify marks retryable.

    With a ``deadline`` (a ``clock()`` value) a retry whose wait would end
    after it is not attempted: the error is raised and the product counts as
    one retryable ERROR, so a web request stays inside its time budget.
    """

    attempt = 0
    while True:
        try:
            return await make_call()
        except ShopifyApiError as exc:
            if not exc.retryable or attempt >= max_retries:
                raise
            wait = _retry_wait(exc, attempt)
            if deadline is not None and clock() + wait > deadline:
                raise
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
    deadline: float | None = None,
    clock: Clock = time.monotonic,
) -> dict[str, Any]:
    """Compare (and with ``apply`` rewrite) live SEO text, product by product.

    ``deadline`` (optional, a ``clock()`` value; the command-line script never
    sets it) bounds a web request: once it has passed, no further product is
    started and the rest are reported NOT_REACHED with reason TIME_BUDGET.
    A product already started is always finished and read back.
    """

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

    results: list[dict[str, Any]] = []
    writes = 0
    consecutive_errors = 0
    stopped: str | None = None
    contacted = False
    time_budget_reached = False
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
        if deadline is not None and (
            clock() >= deadline or (contacted and clock() + pause_seconds >= deadline)
        ):
            results.append({**base, "status": "NOT_REACHED", "reason": "TIME_BUDGET"})
            time_budget_reached = True
            continue
        gid = product["product_gid"]

        async def call(make_call: Callable[[], Awaitable[Any]]) -> Any:
            return await _call(make_call, sleep=sleep, product_gid=gid, max_retries=max_retries,
                               deadline=deadline, clock=clock)

        if contacted and pause_seconds:
            await sleep(pause_seconds)
        contacted = True
        try:
            before = await call(lambda: client.get_product_snapshot(gid))
            problem = remote_identity_problem(
                before, product_gid=product["product_gid"], sku=product["sku"]
            )
            if problem:
                results.append({**base, "status": "SKIPPED", "reason": problem})
                consecutive_errors = 0
                continue
            current = remote_seo(before)
            wanted = {key: _text(value) for key, value in product["seo"].items()}
            if current == wanted:
                results.append({**base, "status": "UNCHANGED"})
                consecutive_errors = 0
                continue
            change = {**base, "before": current, "after": wanted}
            if not apply:
                results.append({**change, "status": "WOULD_UPDATE"})
                writes += 1
                consecutive_errors = 0
                continue

            await call(lambda: client.update_product(
                product_id=gid, product={"seo": dict(product["seo"])},
            ))
            writes += 1
            after = await call(lambda: client.get_product_snapshot(gid))
        except ShopifyApiError as exc:
            consecutive_errors += 1
            logger.warning(
                "SHOPIFY_SEO_RESYNC_ERROR product=%s retryable=%s",
                product["product_gid"], exc.retryable,
            )
            results.append({
                **base, "status": "ERROR", "retryable": bool(exc.retryable),
                "status_code": exc.status_code,
            })
            if consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
                stopped = "SHOPIFY_ERRORS_IN_A_ROW"
                break
            continue

        consecutive_errors = 0
        mismatched = []
        if remote_seo(after) != wanted:
            mismatched.append("seo")
        before_fields, after_fields = guarded_fields(before), guarded_fields(after)
        mismatched.extend(
            key for key in before_fields if before_fields[key] != after_fields[key]
        )
        if mismatched:
            results.append({
                **change, "status": "MISMATCH", "fields": mismatched,
                "read_back": remote_seo(after),
            })
            stopped = "READ_BACK_MISMATCH"
            break
        results.append({**change, "status": "UPDATED"})

    counts: dict[str, int] = {}
    for result in results:
        counts[result["status"]] = counts.get(result["status"], 0) + 1
    return {
        "mode": "APPLY" if apply else "DRY_RUN",
        "products_considered": len(selected),
        "counts": counts,
        "stopped": stopped,
        "time_budget_reached": time_budget_reached,
        "results": results,
    }
