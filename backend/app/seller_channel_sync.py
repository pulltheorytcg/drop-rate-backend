"""Seller-initiated publication using company stores and existing readiness gates."""
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from .access_control import require_owner_portal
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .ebay_sales import EbayListRequest, publish_inventory_to_ebay
from .settings import get_settings
from .seller_inventory_policy import ebay_listing_scope_blocker
from .shopify_pipeline import publish_inventory_to_shopify

router = APIRouter(prefix="/api/v1/owner", tags=["seller-channels"])


class SyncRequest(BaseModel):
    version: int = Field(ge=1)


@router.post("/inventory/{inventory_id}/channels/{channel}/sync")
async def sync_inventory(
    inventory_id: UUID, channel: Literal["shopify", "ebay", "whatnot"], payload: SyncRequest,
    request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)],
):
    settings = get_settings()
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        access = await require_owner_portal(connection)
        item = await connection.fetchrow(
            """select i.id,i.status,i.sale_intent,i.version,p.product_type
               from tcg.inventory_items i join tcg.catalogue_products p on p.id=i.catalogue_id
               where i.id=$1 and i.owner_id=$2""",
            inventory_id, access["owner_id"],
        )
        if item is None:
            raise HTTPException(404, "Inventory item not found")
        if item["version"] != payload.version:
            raise HTTPException(409, "Inventory changed; refresh and try again")
        if item["status"] != "APPROVED" or item["sale_intent"] != "FOR_SALE":
            raise HTTPException(409, "Only approved inventory marked For sale can be synced")
        if channel == "ebay":
            # Managed consignor cards use the same owner-scoped media/intake
            # checks and the shared store's atomic per-owner order allocation.
            # Sealed items still have no supported eBay publication pathway.
            blocker = ebay_listing_scope_blocker(access["owner_type"], item["product_type"])
            if blocker:
                raise HTTPException(409, blocker)
        if channel == "shopify":
            if not settings.shopify_seller_sync_enabled or not settings.shopify_publish_enabled:
                raise HTTPException(409, "Seller sync to Drop Rate Shopify is not enabled yet")
            from .stock_listing_image import ensure_stock_image
            await ensure_stock_image(connection, inventory_id=inventory_id, owner_id=access["owner_id"],
                                     user_id=user.user_id)
            result = await publish_inventory_to_shopify(
                connection, inventory_id=inventory_id, owner_id=access["owner_id"],
                expected_version=payload.version, actor_user_id=user.user_id,
                automation_event_id=None, request_id=request.state.request_id, test_mode=False,
            )
            # Return only the seller-safe status; internal publication plans stay server-side.
            return {"inventory_id": str(inventory_id), "channel": "SHOPIFY", "status": result["status"]}

    if channel == "whatnot":
        # Refused before anything is read or sent unless both Whatnot switches
        # and every credential are in place (whatnot_sales._publish_missing).
        from .whatnot_sales import publish_inventory_to_whatnot

        result = await publish_inventory_to_whatnot(
            request.app.state.db_pool, inventory_id=inventory_id, expected_version=payload.version,
            user_id=user.user_id, request_id=request.state.request_id)
        return {"inventory_id": str(inventory_id), "channel": "WHATNOT", "status": result["status"]}
    if not settings.ebay_seller_sync_enabled or not settings.ebay_publish_enabled or not settings.ebay_shared_store_owner_id:
        raise HTTPException(409, "Seller sync to Drop Rate eBay is not enabled yet")
    result = await publish_inventory_to_ebay(inventory_id, EbayListRequest(version=payload.version), request, user)
    return {"inventory_id": str(inventory_id), "channel": "EBAY", "status": result["status"]}
