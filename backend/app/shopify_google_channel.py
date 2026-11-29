"""Decide whether a published Shopify product is offered to Google.

Google Merchant Center rejects product images smaller than 500x500 px from
31 Jan 2027 (owner decision 29 Nov 2026: such cards stay on the Drop Rate shop
but are not sent to Google). The Online Store publication is never touched
here; only the Google & YouTube channel publication is.

This runs after the shop publication succeeded, so it must never undo or fail
that publication: every problem becomes a status in the returned dict.
"""
from __future__ import annotations

import logging
from typing import Any

from .shopify_client import ShopifyApiError

logger = logging.getLogger(__name__)

GOOGLE_MIN_IMAGE_PX = 500


def google_image_ok(size: tuple[int, int] | None) -> bool:
    return size is not None and size[0] >= GOOGLE_MIN_IMAGE_PX and size[1] >= GOOGLE_MIN_IMAGE_PX


async def sync_google_channel(shopify: Any, *, settings: Any, product_id: str) -> dict[str, Any]:
    publication_id = getattr(settings, "shopify_google_publication_gid", None)
    if not publication_id:
        return {"status": "NOT_CONFIGURED"}
    try:
        size = await shopify.product_featured_image_size(product_id)
        if google_image_ok(size):
            await shopify.publish_product(product_id=product_id, publication_id=publication_id)
            status = "OFFERED_TO_GOOGLE"
        else:
            # Fail closed: unknown size counts as too small.
            await shopify.unpublish_product(product_id=product_id, publication_id=publication_id)
            status = "IMAGE_TOO_SMALL" if size is not None else "IMAGE_SIZE_UNKNOWN"
        published = await shopify.product_published_on_publication(
            product_id=product_id, publication_id=publication_id
        )
    except (ShopifyApiError, ValueError, RuntimeError) as exc:
        logger.exception("Google channel sync failed for Shopify product %s", product_id)
        return {"status": "ERROR", "detail": type(exc).__name__}
    expected = status == "OFFERED_TO_GOOGLE"
    if published is not expected:
        return {"status": "ERROR", "detail": "Google channel state did not match", "image": size}
    return {"status": status, "image": list(size) if size else None,
            "minimum_px": GOOGLE_MIN_IMAGE_PX}
