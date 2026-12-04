"""Founder queue for seller cards that need a person before they go on sale.

One-tap selling (quick_sell.py) puts a seller's card in INSPECTION + FOR_SALE
when its exact printing must be checked by a person (unclear scan, graded, or
worth £50 or more) or when the seller chose Drop Rate to post it. This queue
lets a platform administrator confirm or reject those cards across sellers.

Confirm sets ``identity_confirmed`` (the human check required by CLAUDE.md
section 9), approves the card and publishes it through the normal Shopify
path. For a card Drop Rate posts, confirming also records that Drop Rate has
received it, using an owner-scoped "Held by Drop Rate" location so the sale
can be recorded against an exact place. Every decision is stored in the
item's ``source_record.seller_check`` with the actor and time.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field

from .auth import AuthenticatedUser, require_user
from .channel_sync_wakeup import request_shopify_sync
from .db import user_connection
from .listing_shipping import ensure_listing_profile, missing_shipping_profile
from .quick_sell import (LIVE_STATUSES, _dispatch_location, _publication_reasons,
                         ensure_default_shipping_profile)
from .settings import get_settings
from .shopify_pipeline import publish_inventory_to_shopify
from .stock_listing_image import ensure_stock_image

router = APIRouter(prefix="/api/v1/seller-checks", tags=["seller-checks"])

HELD_BY_DROP_RATE_CODE = "DROP-RATE-HELD"

QUEUE_SQL = """
select i.id,i.owner_id,i.inventory_code,i.version,i.status,i.sale_intent,i.condition,
       i.grading_company,i.grade,coalesce(i.language,p.language) as language,
       i.store_price_minor,i.market_value_minor,i.recommended_retail_minor,
       i.source_record->'quick_sell' as quick_sell,
       p.name,p.set_name,p.card_number,p.variant,p.game,
       o.display_name as seller_name,
       r.decision as scan_decision,r.risk_flags as scan_risk_flags
from tcg.inventory_items i
join tcg.owners o on o.id=i.owner_id and o.owner_type='CONSIGNOR' and o.active
join tcg.catalogue_products p on p.id=i.catalogue_id
left join tcg.recognition_runs r
  on r.id=nullif(i.source_record->>'recognition_run_id','')::uuid and r.owner_id=i.owner_id
where i.status='INSPECTION' and i.sale_intent='FOR_SALE'
order by i.updated_at,i.id
limit 200
"""


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(ge=1, strict=True)
    reason: str | None = Field(default=None, max_length=300)


def _json(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


@router.get("")
async def queue(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        rows = await connection.fetch(QUEUE_SQL)
    items = []
    for row in rows:
        item = dict(row)
        item["quick_sell"] = _json(item["quick_sell"]) or {}
        item["scan_risk_flags"] = _json(item["scan_risk_flags"])
        item["who_posts"] = item["quick_sell"].get("who_posts", "SELF")
        items.append(item)
    return jsonable_encoder({"items": items, "count": len(items)})


async def _held_location(connection, owner_id: UUID) -> UUID:
    existing = await connection.fetchval(
        "select id from tcg.storage_locations where owner_id=$1 and code=$2",
        owner_id, HELD_BY_DROP_RATE_CODE)
    if existing is not None:
        return existing
    return await connection.fetchval(
        """insert into tcg.storage_locations(owner_id,code,label,location_type,active,notes)
           values($1,$2,'Held by Drop Rate','OTHER',true,
                  'Created when Drop Rate received this seller''s card to post it.')
           returning id""",
        owner_id, HELD_BY_DROP_RATE_CODE)


# Drop Rate has now confirmed this card itself, so the seller's under-£50
# confirmation (quick_sell.identity_basis) no longer limits a later £50+
# re-list: mark it DROP_RATE_CONFIRMED. Plan 16 WP-B4.
CONFIRM_SQL = """update tcg.inventory_items set
     identity_confirmed=true,status='APPROVED',storage_location_id=$4,
     source_record=coalesce(source_record,'{}'::jsonb) || jsonb_build_object('seller_check',$5::jsonb)
       || case when jsonb_typeof(source_record->'quick_sell')='object'
            then jsonb_build_object('quick_sell',
                   (source_record->'quick_sell') || '{"identity_basis":"DROP_RATE_CONFIRMED"}'::jsonb)
            else '{}'::jsonb end,
     version=version+1,updated_at=clock_timestamp()
   where id=$1 and owner_id=$2 and version=$3
   returning id,owner_id,inventory_code,status,sale_intent,version"""
DROP_RATE_CONFIRMED_BASIS = "DROP_RATE_CONFIRMED"


@router.post("/{inventory_id}/confirm")
async def confirm(inventory_id: UUID, payload: Decision, request: Request,
                  user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    settings = get_settings()
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        item = await connection.fetchrow(
            """select i.id,i.owner_id,i.version,i.status,i.sale_intent,i.storage_location_id,
                      i.source_record->'quick_sell' as quick_sell,
                      i.catalogue_id,i.grading_company,i.grade,p.product_type,p.game,
                      (select pr.attributes->'figure_details' from tcg.catalogue_product_profiles pr
                        where pr.catalogue_id=i.catalogue_id) as figure_details
               from tcg.inventory_items i join tcg.owners o on o.id=i.owner_id
               join tcg.catalogue_products p on p.id=i.catalogue_id
               where i.id=$1 and o.owner_type='CONSIGNOR' for update of i""",
            inventory_id)
        if item is None:
            raise HTTPException(404, "Seller card not found")
        if item["version"] != payload.version:
            raise HTTPException(409, "This card changed. Refresh the list and try again.")
        if item["status"] != "INSPECTION" or item["sale_intent"] != "FOR_SALE":
            raise HTTPException(409, "This card is no longer waiting for a check.")
        quick = _json(item["quick_sell"]) or {}
        location = item["storage_location_id"]
        if quick.get("who_posts") == "DROP_RATE":
            location = await _held_location(connection, item["owner_id"])
        if location is None:
            # Sent by the old listing form (no one-tap marker): the seller
            # keeps and posts it, the same default the one-tap path uses.
            location = await _dispatch_location(connection, item["owner_id"])
        if location is None:
            raise HTTPException(409, "This card has no place recorded. Ask the seller to choose who posts it.")
        missing = await missing_shipping_profile(connection, item["owner_id"], dict(item))
        if missing is not None:
            # 3 Dec 2026: a comic was approved here with only a RAW_CARD profile
            # and then failed to publish every six hours. Refuse instead.
            raise HTTPException(409, (
                f"This seller has no {missing[0]} postage profile, so this item would be approved but "
                "could never go on sale. Set up that postage for the seller first, or reject it with a reason."))
        if item["product_type"] == "CARD":
            graded = bool((item["grading_company"] or "").strip() or (item["grade"] or "").strip())
            await ensure_default_shipping_profile(connection, item["owner_id"], user.user_id, graded=graded)
        else:
            await ensure_listing_profile(connection, item["owner_id"], user.user_id, dict(item))
        check = {"decision": "CONFIRMED", "actor_user_id": str(user.user_id),
                 "at": datetime.now(timezone.utc).isoformat(),
                 "received_by_drop_rate": quick.get("who_posts") == "DROP_RATE"}
        row = await connection.fetchrow(
            CONFIRM_SQL, inventory_id, item["owner_id"], payload.version, location, json.dumps(check))
        if row is None:
            raise HTTPException(409, "This card changed. Refresh the list and try again.")
        updated = dict(row)

    request_shopify_sync(request)
    if not (settings.shopify_seller_sync_enabled and settings.shopify_publish_enabled):
        return jsonable_encoder({"state": "QUEUED", "item": updated, "reasons": [
            "Confirmed. Shopify listing is switched off right now; it goes live once it is switched on."]})
    picture: dict[str, Any] = {}
    try:
        async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
            picture = await ensure_stock_image(
                connection, inventory_id=inventory_id, owner_id=updated["owner_id"], user_id=user.user_id)
            result = await publish_inventory_to_shopify(
                connection, inventory_id=inventory_id, owner_id=updated["owner_id"],
                expected_version=int(updated["version"]), actor_user_id=user.user_id,
                automation_event_id=None, request_id=request.state.request_id, test_mode=False)
    except HTTPException as exc:
        return jsonable_encoder({"state": "QUEUED", "item": updated,
                                 "reasons": _publication_reasons(exc.detail, picture)})
    state = "LIVE" if result.get("status") in LIVE_STATUSES else "QUEUED"
    return jsonable_encoder({"state": state, "item": updated, "reasons": []})


@router.post("/{inventory_id}/reject")
async def reject(inventory_id: UUID, payload: Decision, request: Request,
                 user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    reason = (payload.reason or "").strip() or "Drop Rate could not confirm the exact version."
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        check = {"decision": "REJECTED", "reason": reason, "actor_user_id": str(user.user_id),
                 "at": datetime.now(timezone.utc).isoformat()}
        row = await connection.fetchrow(
            """update tcg.inventory_items i set
                 status='DRAFT',sale_intent='PERSONAL_COLLECTION',
                 source_record=coalesce(i.source_record,'{}'::jsonb) || jsonb_build_object('seller_check',$3::jsonb),
                 version=i.version+1,updated_at=clock_timestamp()
               from tcg.owners o
               where i.id=$1 and i.version=$2 and o.id=i.owner_id and o.owner_type='CONSIGNOR'
                 and i.status='INSPECTION' and i.sale_intent='FOR_SALE'
               returning i.id,i.inventory_code,i.status,i.sale_intent,i.version""",
            inventory_id, payload.version, json.dumps(check))
        if row is None:
            raise HTTPException(409, "This card changed or is no longer waiting. Refresh the list.")
    return jsonable_encoder({"state": "IN_COLLECTION", "item": dict(row), "reasons": [reason]})
