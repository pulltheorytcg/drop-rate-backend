"""Decide whether a published Shopify product is offered to Google.

Google Merchant Center rejects product images smaller than 500x500 px from
31 Jan 2027 (owner decision 29 Nov 2026: such cards stay on the Drop Rate shop
but are not sent to Google). The Online Store publication is never touched
here; only the Google & YouTube channel publication is.

Owner decision 13 Dec 2026 (Plan 30): One Piece listings whose picture is
Bandai's official card-list image carry a large "SAMPLE" watermark, which
Google rejects as a promotional overlay and which counts against the
Merchant Center misrepresentation review. They stay on the shop, eBay and
Whatnot but are not offered to Google until a clean official picture is set
(owner rule 13 Dec 2026: stock pictures only, never our own photo or an altered one).

Owner decision 13 Dec 2026 (Plan 31 P2): Dragon Ball Pre-Release printings whose
picture is Bandai's standard card-list image show a different printing from the
one sold (CLAUDE.md section 9). They stay on the shop but are not offered to Google.

This runs after the shop publication succeeded, so it must never undo or fail
that publication: every problem becomes a status in the returned dict.
"""
from __future__ import annotations

import logging
from typing import Any

from .shopify_client import ShopifyApiError

logger = logging.getLogger(__name__)

GOOGLE_MIN_IMAGE_PX = 500
SAMPLE_WATERMARK_PICTURE = "SAMPLE_WATERMARK_PICTURE"
# Hosts whose card pictures carry Bandai's "SAMPLE" watermark.
# Also Bandai's Dragon Ball Super Masters card list on dbs-cardgame.com: on
# 29 Dec 2026 all 22 listings on Google with such a picture carried the mark.
# Owner rule 29 Dec 2026: any game may be offered to Google "as long as the
# images don't have a watermark across it".
SAMPLE_WATERMARK_HOST_PATTERN = (
    r"^https?://([a-z0-9-]+\.)*(onepiece-cardgame\.com/|dbs-cardgame\.com/images/cardlist/)"
)

# True when the copies' picture is a Bandai card-list image and none of them
# has our own approved photo (FIRST_PARTY inventory picture), which would be
# shown instead. A picture still awaiting review counts (29 Dec 2026: six live
# listings showed a PENDING Bandai picture and were on Google); only a revoked
# or rejected one does not. Read-only; tcg_api already reads media_assets.
SAMPLE_WATERMARK_SQL = f"""
select exists(
  select 1 from tcg.inventory_items i
  join tcg.media_assets a on a.catalogue_id = i.catalogue_id or a.inventory_id = i.id
  where i.id = any($1::uuid[])
    and a.approval_status in ('APPROVED', 'PENDING') and a.revoked_at is null
    and coalesce(a.media_kind, 'IMAGE') = 'IMAGE'
    and a.public_source_url ~* '{SAMPLE_WATERMARK_HOST_PATTERN}'
) and not exists(
  select 1 from tcg.media_assets a
  where a.inventory_id = any($1::uuid[]) and a.scope = 'INVENTORY_ITEM'
    and a.approval_status = 'APPROVED' and a.revoked_at is null
    and coalesce(a.media_kind, 'IMAGE') = 'IMAGE'
)
"""


PRE_RELEASE_STANDARD_PICTURE = "PRE_RELEASE_STANDARD_PICTURE"
# Bandai's Dragon Ball card-list pictures show the standard print.
STANDARD_PRINT_HOST_PATTERN = r"^https?://([a-z0-9-]+\.)*dbs-cardgame\.com/images/cardlist/"

# True when the copies are a Pre-Release printing whose approved picture is the
# standard print's card-list image. Read-only.
PRE_RELEASE_STANDARD_SQL = f"""
select exists(
  select 1 from tcg.inventory_items i
  join tcg.catalogue_products p on p.id = i.catalogue_id
  join tcg.media_assets a on a.catalogue_id = i.catalogue_id or a.inventory_id = i.id
  where i.id = any($1::uuid[])
    and p.set_name ~* 'pre-?release'
    and a.approval_status = 'APPROVED' and a.revoked_at is null
    and coalesce(a.media_kind, 'IMAGE') = 'IMAGE'
    and a.public_source_url ~* '{STANDARD_PRINT_HOST_PATTERN}'
)
"""

async def google_withhold_reason(connection: Any, inventory_ids: list[Any]) -> str | None:
    """Why these copies' Shopify product must not be offered to Google, or None.

    Fails closed: if the check itself fails the product is withheld, since
    a later publish or the founder route can always offer it again.
    """

    ids = [str(value) for value in inventory_ids if value]
    if not ids:
        return None
    try:
        for reason, sql in ((SAMPLE_WATERMARK_PICTURE, SAMPLE_WATERMARK_SQL),
                            (PRE_RELEASE_STANDARD_PICTURE, PRE_RELEASE_STANDARD_SQL)):
            if await connection.fetchval(sql, ids):
                return reason
    except Exception:  # noqa: BLE001 - the shop publication must never fail here
        logger.exception("Google withhold check failed for inventory %s", ids)
        return "WITHHOLD_CHECK_FAILED"
    return None


def google_image_ok(size: tuple[int, int] | None) -> bool:
    return size is not None and size[0] >= GOOGLE_MIN_IMAGE_PX and size[1] >= GOOGLE_MIN_IMAGE_PX


async def sync_google_channel(
    shopify: Any,
    *,
    settings: Any,
    product_id: str,
    withhold_reason: str | None = None,
) -> dict[str, Any]:
    publication_id = getattr(settings, "shopify_google_publication_gid", None)
    if not publication_id:
        return {"status": "NOT_CONFIGURED"}
    size = None
    try:
        if withhold_reason:
            # Plan 30: withheld whatever the picture size.
            await shopify.unpublish_product(product_id=product_id, publication_id=publication_id)
            status = withhold_reason
        elif google_image_ok(size := await shopify.product_featured_image_size(product_id)):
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
