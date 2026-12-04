"""Offer Drop Rate's Shopify listings on Whatnot's Shopify sales channel.

The owner connected Whatnot's Shopify app on 4 Dec 2026. Shopify then holds a
publication "Channel Catalog ... for Whatnot" containing the products that
existed when the app was installed (it does not add new ones by itself). The
publisher published new listings to the Online Store publication only, so a
card listed afterwards never reached Whatnot.

``TCG_SHOPIFY_WHATNOT_PUBLICATION_ID`` (a ``gid://shopify/Publication/<n>``)
switches this on. Unset, nothing here runs and the publisher is exactly as
before.

* ``sync_whatnot_channel`` runs after the shop publication succeeded (the same
  place the Google channel step runs). It publishes the product to the Whatnot
  publication if it is not already there and reads the state back. It never
  fails or undoes the Shopify listing: a problem is returned as a status with
  our own reason code, logged, and raised as a founder Action Required item
  (CHANNEL, ``WHATNOT_PUBLICATION_FAILED``), closed again when a later run
  succeeds.
* Stopping selling and a sale set the Shopify product to Draft or Archived,
  which takes it off every sales channel, Whatnot included; that is how the
  Online Store publication is handled too, so nothing extra is unpublished.
* Founder routes (platform admin): a dry run lists live products missing from
  the Whatnot publication; apply needs an exact confirmation word, names the
  products (at most 50 per call) and touches only those. Nothing changes any
  product, price or stock: only the product's channel publication.
"""
from __future__ import annotations

import logging
import re
import time
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from .access_control import require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .channel_alerts import WHATNOT_PUBLICATION_FAILED, clear_channel_alert, raise_channel_alert
from .settings import get_settings
from .shopify_client import ShopifyApiError

logger = logging.getLogger(__name__)

PUBLICATION_GID = re.compile(r"gid://shopify/Publication/[1-9][0-9]{0,19}")
PRODUCT_GID = re.compile(r"gid://shopify/Product/[1-9][0-9]{0,19}")
CONFIRMATION = "PUBLISH_TO_WHATNOT"
MAX_APPLY = 50
APPLY_TIME_BUDGET_SECONDS = 45.0
REPORT_PAGE_SIZE = 100
REPORT_MAX_PAGES = 30

# Set at application start (main.py) so a failure can raise the founder alert
# from inside any caller of the publisher, which only holds one connection.
_alert_pool: Any = None
clock = time.monotonic


def use_alert_pool(pool: Any) -> None:
    global _alert_pool
    _alert_pool = pool


def whatnot_publication_id(settings: Any) -> str | None:
    """The configured publication, or None when unset. A malformed value is an error."""
    value = getattr(settings, "shopify_whatnot_publication_id", None)
    if value is None or not str(value).strip():
        return None
    value = str(value).strip()
    if not PUBLICATION_GID.fullmatch(value):
        raise ValueError("TCG_SHOPIFY_WHATNOT_PUBLICATION_ID must be gid://shopify/Publication/<number>")
    return value


async def _alert(product_id: str, reason: str) -> None:
    if _alert_pool is None:
        logger.error("WHATNOT_PUBLICATION_ALERT_NOT_RAISED product=%s reason=no_pool", product_id)
        return
    await raise_channel_alert(_alert_pool, WHATNOT_PUBLICATION_FAILED, product_id, metadata={"reason": reason})


async def _clear(product_id: str) -> None:
    if _alert_pool is not None:
        await clear_channel_alert(_alert_pool, WHATNOT_PUBLICATION_FAILED, product_id)


async def sync_whatnot_channel(shopify: Any, *, settings: Any, product_id: str) -> dict[str, Any]:
    """Put a just-published Shopify product on the Whatnot channel. Never raises."""
    try:
        publication_id = whatnot_publication_id(settings)
    except ValueError:
        reason = "INVALID_PUBLICATION_ID"
        logger.error("WHATNOT_PUBLICATION_FAILED product=%s reason=%s", product_id, reason)
        await _alert(product_id, reason)
        return {"status": "ERROR", "reason": reason}
    if publication_id is None:
        return {"status": "NOT_CONFIGURED"}
    already = False
    try:
        already = await shopify.product_published_on_publication(product_id=product_id, publication_id=publication_id)
        if not already:
            # publishablePublish is idempotent: a retry after a lost response is harmless.
            await shopify.publish_product(product_id=product_id, publication_id=publication_id)
            published = await shopify.product_published_on_publication(
                product_id=product_id, publication_id=publication_id)
        else:
            published = True
    except (ShopifyApiError, ValueError, RuntimeError) as exc:
        reason = "SHOPIFY_" + type(exc).__name__.upper()
        logger.error("WHATNOT_PUBLICATION_FAILED product=%s reason=%s", product_id, reason)
        await _alert(product_id, reason)
        return {"status": "ERROR", "reason": reason}
    if not published:
        reason = "NOT_ON_CHANNEL_AFTER_PUBLISH"
        logger.error("WHATNOT_PUBLICATION_FAILED product=%s reason=%s", product_id, reason)
        await _alert(product_id, reason)
        return {"status": "ERROR", "reason": reason}
    await _clear(product_id)
    return {"status": "ALREADY_ON_WHATNOT" if already else "OFFERED_ON_WHATNOT"}


# ------------------------------------------------------------------ founder backfill
MISSING_QUERY = """
query DropRateWhatnotChannelReport($first: Int!, $after: String, $store: ID!, $whatnot: ID!) {
  products(first: $first, after: $after, query: "status:active", sortKey: ID) {
    pageInfo { hasNextPage endCursor }
    nodes {
      id
      title
      status
      onStore: publishedOnPublication(publicationId: $store)
      onWhatnot: publishedOnPublication(publicationId: $whatnot)
    }
  }
}
"""


async def missing_products(shopify: Any, *, store_publication_id: str, whatnot_publication_id: str) -> dict[str, Any]:
    """Live products (ACTIVE and on the shop) that are not on the Whatnot channel. Reads only."""
    after: str | None = None
    live = 0
    missing: list[dict[str, Any]] = []
    for _page in range(REPORT_MAX_PAGES):
        data = await shopify.graphql(query=MISSING_QUERY, variables={
            "first": REPORT_PAGE_SIZE, "after": after, "store": store_publication_id,
            "whatnot": whatnot_publication_id})
        products = (data or {}).get("products")
        if not isinstance(products, dict) or not isinstance(products.get("nodes"), list):
            raise ShopifyApiError("Shopify product list returned an invalid response")
        for node in products["nodes"]:
            if not isinstance(node, dict) or not PRODUCT_GID.fullmatch(str(node.get("id") or "")):
                raise ShopifyApiError("Shopify product list returned an invalid product")
            if node.get("status") != "ACTIVE" or node.get("onStore") is not True:
                continue
            live += 1
            if node.get("onWhatnot") is not True:
                missing.append({"product_gid": node["id"], "title": str(node.get("title") or "")[:200]})
        page = products.get("pageInfo") or {}
        if not page.get("hasNextPage"):
            return {"live_products": live, "missing": missing, "complete": True}
        after = page.get("endCursor")
        if not after:
            raise ShopifyApiError("Shopify product list returned no cursor")
    return {"live_products": live, "missing": missing, "complete": False}


async def apply_backfill(shopify: Any, *, product_ids: list[str], store_publication_id: str,
                         whatnot_publication_id: str) -> dict[str, Any]:
    """Add the named products to the Whatnot channel, each re-checked and read back."""
    deadline = clock() + APPLY_TIME_BUDGET_SECONDS
    results: list[dict[str, Any]] = []
    for index, product_id in enumerate(product_ids):
        if clock() >= deadline:
            results.extend({"product_gid": pid, "status": "NOT_REACHED"} for pid in product_ids[index:])
            break
        try:
            data = await shopify.graphql(query="""
                query DropRateWhatnotChannelCheck($id: ID!, $store: ID!, $whatnot: ID!) {
                  product(id: $id) { id status onStore: publishedOnPublication(publicationId: $store)
                                     onWhatnot: publishedOnPublication(publicationId: $whatnot) }
                }""", variables={"id": product_id, "store": store_publication_id, "whatnot": whatnot_publication_id})
            product = (data or {}).get("product")
            if not isinstance(product, dict):
                results.append({"product_gid": product_id, "status": "SKIPPED_NOT_FOUND"})
                continue
            if product.get("onWhatnot") is True:
                results.append({"product_gid": product_id, "status": "ALREADY_ON_WHATNOT"})
                continue
            if product.get("status") != "ACTIVE" or product.get("onStore") is not True:
                # Only live shop listings go to Whatnot; a draft or archived card is never offered.
                results.append({"product_gid": product_id, "status": "SKIPPED_NOT_LIVE"})
                continue
            await shopify.publish_product(product_id=product_id, publication_id=whatnot_publication_id)
            published = await shopify.product_published_on_publication(
                product_id=product_id, publication_id=whatnot_publication_id)
        except (ShopifyApiError, ValueError, RuntimeError) as exc:
            results.append({"product_gid": product_id, "status": "ERROR", "reason": "SHOPIFY_" + type(exc).__name__.upper()})
            continue
        if published:
            await _clear(product_id)
            results.append({"product_gid": product_id, "status": "OFFERED_ON_WHATNOT"})
        else:
            results.append({"product_gid": product_id, "status": "ERROR", "reason": "NOT_ON_CHANNEL_AFTER_PUBLISH"})
    counts: dict[str, int] = {}
    for row in results:
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    return {"results": results, "counts": counts}


def _publications(settings: Any) -> tuple[str, str]:
    try:
        whatnot = whatnot_publication_id(settings)
    except ValueError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if whatnot is None:
        raise HTTPException(status_code=503, detail="TCG_SHOPIFY_WHATNOT_PUBLICATION_ID is not set")
    if not settings.shopify_publication_gid:
        raise HTTPException(status_code=503, detail="Shopify shop publication is not configured")
    return settings.shopify_publication_gid, whatnot


router = APIRouter(prefix="/api/v1/founder/shopify/whatnot-channel", tags=["shopify"],
                   dependencies=[Depends(require_platform_admin_request)])


class WhatnotChannelApply(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: Literal["PUBLISH_TO_WHATNOT"]
    product_ids: list[str] = Field(min_length=1, max_length=MAX_APPLY)


@router.get("/report")
async def whatnot_channel_report(user: Annotated[AuthenticatedUser, Depends(require_user)],
                                 limit: int = Query(default=MAX_APPLY, ge=1, le=MAX_APPLY)) -> dict:
    """Dry run: live shop products missing from the Whatnot channel. Changes nothing."""
    from .shopify_one_off_jobs import shopify_client_for
    settings = get_settings()
    store, whatnot = _publications(settings)
    client = shopify_client_for(settings)
    try:
        async with client.session():
            found = await missing_products(client, store_publication_id=store, whatnot_publication_id=whatnot)
    except ShopifyApiError as exc:
        raise HTTPException(status_code=502, detail="Shopify could not list products: " + type(exc).__name__) from exc
    missing = found["missing"]
    return {"mode": "DRY_RUN", "live_products": found["live_products"], "missing_count": len(missing),
            "list_complete": found["complete"], "missing": missing,
            "product_ids_to_apply": [row["product_gid"] for row in missing[:limit]],
            "apply": {"confirm": CONFIRMATION, "max_per_call": MAX_APPLY},
            "note": "Nothing was changed. Apply publishes only the named products to the Whatnot channel; "
                    "no product, price or stock changes."}


@router.post("/apply")
async def whatnot_channel_apply(payload: WhatnotChannelApply,
                                user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Add the named live products to the Whatnot channel (bounded batch)."""
    from .shopify_one_off_jobs import shopify_client_for
    ids = list(dict.fromkeys(payload.product_ids))
    bad = [pid for pid in ids if not PRODUCT_GID.fullmatch(pid)]
    if bad:
        raise HTTPException(status_code=422, detail="product_ids must be gid://shopify/Product/<number>")
    settings = get_settings()
    store, whatnot = _publications(settings)
    client = shopify_client_for(settings)
    async with client.session():
        report = await apply_backfill(client, product_ids=ids, store_publication_id=store,
                                      whatnot_publication_id=whatnot)
    logger.info("WHATNOT_CHANNEL_BACKFILL actor=%s counts=%s", user.user_id, report["counts"])
    return {"mode": "APPLY", **report}
