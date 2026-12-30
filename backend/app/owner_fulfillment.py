"""Owner-isolated, read-only Shopify dispatch queue for Seller Hub and founders.

No customer address, label, Shopify fulfillment mutation or financial write is
available on this surface. A storage location or inventory owner does not prove
physical custody. The queue deliberately fails closed until shipper verification,
postage provider setup, and exact Shopify fulfillment-order preflight are built.
"""
from __future__ import annotations

from typing import Annotated, Any, Mapping
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder

from datetime import datetime, timezone

from .access_control import current_access_context
from .order_labels import label_view, labels_for_rows
from .order_status import card_status, tracking_events
from .posting_rules import (
    SERVICE_LABELS, UNTRACKED, UNTRACKED_INSTRUCTION, is_untracked_post, post_by, required_service,
)
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .settings import get_settings
from .seller_shipping_charges import (
    ShippingCostReviewRequired,
    SHIPPING_CHARGES_QUERY,
    shipping_charge_breakdown,
)
from .shopify_client import ShopifyAdminClient, ShopifyApiError
from .shopify_packing_slip import PackingSlipNotReady, build_shopify_owner_packing_slip
from .shipping_labels import drop_unbought_states, labels_enabled, to_ship_label_states
from .untracked_postage import untracked_order_items
from .shopify_shipping_labels import (
    ORDER_SHIPPING_QUERY, canonical_shopify_order_gid,
    canonical_shopify_line_gid, ensure_label_api_version,
    evaluate_remote_shipping,
)



router = APIRouter(prefix="/api/v1/fulfilment", tags=["seller-fulfilment"])

# Deliberately not flags supplied by the client. Activating fulfillment requires
# a separate reviewed migration + provider readback, not a UI-only toggle.
CAPABILITIES = {
    "shopify_order_allocation": True,
    "carrier_label_purchase": False,
    "dispatch_confirmation": False,
    "shopify_tracking_sync": False,
    "buyer_address_access": False,
}


def evaluate_dispatch_review(row: Mapping[str, Any]) -> dict[str, Any]:
    """Classify one exact physical order-item allocation, without guessing.

    A PAID order in our database is not proof that Shopify still has an open
    fulfillment order; checkout refund/cancel and custody can change later.
    """
    blockers: list[str] = []
    if str(row.get("order_status") or "").upper() != "PAID":
        blockers.append("ORDER_REFUND_REVIEW_REQUIRED")
    if str(row.get("physical_status") or "").upper() != "SOLD":
        blockers.append("PHYSICAL_INVENTORY_STATE_MISMATCH")
    if str(row.get("source") or "").upper() == "EBAY":
        # eBay sales are tied to their eBay order line, not a Shopify one.
        if (not row.get("ebay_order_id")
                or str(row.get("ebay_order_id")) != str(row.get("source_reference") or "")):
            blockers.append("EBAY_ALLOCATION_INCOMPLETE")
    elif (
        not row.get("shopify_line_item_id")
        or not row.get("shopify_variant_gid")
        or str(row.get("shopify_order_id") or "") != str(row.get("source_reference") or "")
    ):
        blockers.append("SHOPIFY_ALLOCATION_INCOMPLETE")

    # Nothing in the current storage_locations table establishes the actual
    # shipping custodian or validated return address. Even a non-NULL location
    # must NOT grant access to protected buyer delivery addresses.
    blockers.append("PHYSICAL_SHIPPER_UNVERIFIED")
    blockers.append("CARRIER_AND_SHOPIFY_FULFILMENT_NOT_CONNECTED")
    return {
        "state": "REVIEW_REQUIRED" if len(blockers) > 2 else "AWAITING_DISPATCH_SETUP",
        "blockers": blockers,
        "can_buy_label": False,
        "can_confirm_dispatched": False,
    }


def posting_state(row: Mapping[str, Any]) -> dict[str, Any]:
    """Posted / delivered status for one sold line (plan 16 WP-C1, option b).

    Drop Rate buys the label in Shopify admin and sends it to the seller; the
    seller then confirms "posted" (order_posting.py). Cards Drop Rate posts
    itself are not the seller's to mark. Never includes buyer details. The
    app-driven label/fulfilment capabilities above stay off.
    """
    who_posts = "DROP_RATE" if row.get("who_posts") == "DROP_RATE" else "SELF"
    posted = row.get("posted_at") is not None
    if str(row.get("source") or "").upper() == "EBAY":
        # eBay sales: the same test against the eBay order link (order_labels.py).
        linked = bool(row.get("ebay_order_id")) \
            and str(row.get("ebay_order_id")) == str(row.get("source_reference") or "")
    else:
        linked = bool(row.get("shopify_line_item_id")) \
            and str(row.get("shopify_order_id") or "") == str(row.get("source_reference") or "")
    sold_line = (
        str(row.get("order_status") or "").upper() == "PAID"
        and str(row.get("physical_status") or "").upper() == "SOLD"
        and linked
    )
    placed_at = row.get("placed_at")
    deadline = post_by(placed_at) if isinstance(placed_at, datetime) else None
    untracked = is_untracked_post(row)
    service = UNTRACKED if untracked else required_service(row.get("net_sale_minor"))
    return {
        "who_posts": who_posts,
        # Owner decision 29 Nov 2026: post within 2 working days; tracked
        # always; Special Delivery for cards over £75. Owner decision 30 Dec
        # 2026: untracked only when the buyer chose it (untracked_postage.py).
        "post_by": deadline,
        "post_overdue": bool(deadline and not posted and sold_line
                             and datetime.now(timezone.utc).date() > deadline),
        "postage_service": service,
        "postage_service_label": SERVICE_LABELS[service],
        "posting": {
            "posted_at": row.get("posted_at"),
            "carrier": row.get("carrier"),
            "tracking_number": row.get("tracking_number"),
            "tracking_url": row.get("tracking_url"),
            "delivered_at": row.get("delivered_at"),
        },
        "can_mark_posted": sold_line and not posted and who_posts == "SELF",
        "can_add_tracking": posted and not row.get("tracking_number") and who_posts == "SELF" and not untracked,
        **({"untracked_postage": True, "posting_instruction": UNTRACKED_INSTRUCTION} if untracked else {}),
    }


@router.get("/to-ship")
async def owner_to_ship(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    limit: int = Query(default=25, ge=1, le=50),
    offset: int = Query(default=0, ge=0),
) -> dict:
    """Owner-specific potentially dispatchable order lines; never buyer PII."""
    async with user_connection(
        request.app.state.db_pool, user.user_id, request.state.request_id,
    ) as connection:
        access = await current_access_context(connection)
        # Restricted owners and founders see their OWN physical inventory only.
        # Platform-admin access never implies arbitrary seller shipping custody.
        owner_id = access["owner_id"]
        total = await connection.fetchval(
            """
            select count(*)::int
            from tcg.order_items oi
            join tcg.orders o on o.id=oi.order_id
            join tcg.inventory_items i
              on i.id=oi.inventory_id and i.owner_id=$1
            where oi.owner_id=$1
              and o.source in ('SHOPIFY','EBAY','WHATNOT')
              and o.status in ('PAID','PARTIALLY_REFUNDED')
            """,
            owner_id,
        )
        # Still to post: no posting record yet. The page counts these and lists them first, so an
        # order leaves "To post" as soon as posting is recorded (by hand, or read from Shopify/eBay).
        to_post = await connection.fetchval(
            """
            select count(*)::int
            from tcg.order_items oi
            join tcg.orders o on o.id=oi.order_id
            join tcg.inventory_items i
              on i.id=oi.inventory_id and i.owner_id=$1
            where oi.owner_id=$1
              and o.source in ('SHOPIFY','EBAY','WHATNOT')
              and o.status in ('PAID','PARTIALLY_REFUNDED')
              and not exists (select 1 from tcg.order_item_fulfilments pf
                              where pf.order_item_id=oi.id and pf.owner_id=$1
                                and pf.posted_at is not null)
            """,
            owner_id,
        )
        rows = await connection.fetch(
            """
            select
              oi.id as order_item_id,
              o.order_number, o.source_reference, o.status as order_status,
              o.placed_at, o.source, eol.ebay_order_id,
              i.id as inventory_id, i.inventory_code, i.status as physical_status,
              p.name as card_name, p.game, p.set_name, p.card_number,
              oi.net_sale_minor,
              sol.shopify_order_id, sol.shopify_line_item_id,
              sol.shopify_variant_gid,
              coalesce(i.source_record->'quick_sell'->>'who_posts','SELF') as who_posts,
              f.posted_at, f.carrier, f.tracking_number, f.tracking_url,
              f.delivered_at, f.delivered_source, f.carrier_status,
              f.estimated_delivery_at,
              exists(select 1 from tcg.financial_ledger_entries le
                     where le.owner_id=$1
                       and le.source_key='release:'||oi.id::text||':available') as released
            from tcg.order_items oi
            join tcg.orders o on o.id=oi.order_id
            join tcg.inventory_items i
              on i.id=oi.inventory_id and i.owner_id=$1
            join tcg.catalogue_products p on p.id=i.catalogue_id
            left join tcg.shopify_order_item_links sol
              on sol.order_item_id=oi.id and sol.owner_id=$1
            left join tcg.ebay_order_item_links eol
              on eol.order_item_id=oi.id and eol.owner_id=$1
            left join tcg.order_item_fulfilments f
              on f.order_item_id=oi.id and f.owner_id=$1
            where oi.owner_id=$1
              and o.source in ('SHOPIFY','EBAY','WHATNOT')
              and o.status in ('PAID','PARTIALLY_REFUNDED')
            order by (f.posted_at is not null),o.placed_at desc,oi.id
            limit $2 offset $3
            """,
            owner_id, limit, offset,
        )
        events = await tracking_events(connection, [row["order_item_id"] for row in rows])
        labels_ready, labels = await labels_for_rows(connection, rows)
        # In-app labels (default OFF). While off, nothing is read and the
        # response below is exactly what it was before labels existed.
        label_states = (
            await to_ship_label_states(connection, access, [
                row["order_item_id"] for row in rows
                if str(row.get("source") or "").upper() != "EBAY"  # eBay lines use order_labels.py
            ])
            if labels_enabled() else None
        )
    # Buyer chose untracked postage (default OFF: reads nothing and marks nothing).
    untracked = await untracked_order_items(request.app.state.db_pool, request.state.request_id, [
        row["order_item_id"] for row in rows if str(row.get("source") or "").upper() == "SHOPIFY"])
    if untracked and label_states is not None:
        # No label is offered for these. One already bought is still shown, and is then the route.
        untracked -= drop_unbought_states(label_states, untracked)

    items: list[dict[str, Any]] = []
    for row in rows:
        record = dict(row)
        if record["order_item_id"] in untracked:
            record["untracked_postage"] = True
        review = evaluate_dispatch_review(record)
        posting = posting_state(record)
        items.append({
            "order_item_id": record["order_item_id"],
            "order_number": record["order_number"],
            "placed_at": record["placed_at"],
            "order_status": record["order_status"],
            # The seller's own item (the query joins on i.owner_id=$1): lets the page ask the
            # owned-item picture route for this exact copy. Not a buyer detail.
            "inventory_id": record.get("inventory_id"),
            "inventory_code": record["inventory_code"],
            "card_name": record["card_name"],
            "game": record["game"],
            "set_name": record["set_name"],
            "card_number": record["card_number"],
            "net_sale_minor": record["net_sale_minor"],
            **review,
            **posting,
            # eBay sales: "Label ready" / "Label on its way" (order_labels.py).
            **label_view(record, labels.get(record["order_item_id"]), labels_ready=labels_ready,
                         founder=False, base=posting),
            # Plan 16 automation: one plain stage for delivery and money, plus
            # the carrier's scans (status and time only, never addresses).
            **card_status(record, events.get(record["order_item_id"])),
        })
        if (label_states is not None and record["order_item_id"] in label_states
                and items[-1]["channel"] != "EBAY"):
            # A Shopify-bought label has its own key. ``label`` stays what
            # order_labels.py says (None for Shopify, the uploaded label for eBay).
            items[-1]["shopify_label"] = label_states[record["order_item_id"]]
    return jsonable_encoder({
        "total": int(total or 0),
        "to_post": int(to_post or 0),
        "limit": limit,
        "offset": offset,
        "items": items,
        "capabilities": CAPABILITIES.copy(),
        "note": "Dispatch remains on hold until shipper, genuine label and Shopify fulfillment checks are verified.",
    })


def _shipping_admin_client() -> ShopifyAdminClient:
    settings = get_settings()
    if not all((
        settings.shopify_shop_domain, settings.shopify_client_id,
        settings.shopify_client_secret, settings.shopify_api_version,
    )):
        raise HTTPException(status_code=503, detail="Shopify connection is not configured")
    try:
        ensure_label_api_version(settings.shopify_api_version)
    except ValueError as exc:
        raise HTTPException(status_code=503, detail="Shopify shipping API version is outdated") from exc
    return ShopifyAdminClient(
        shop_domain=settings.shopify_shop_domain,
        client_id=settings.shopify_client_id,
        client_secret=settings.shopify_client_secret,
        api_version=settings.shopify_api_version,
    )


@router.get("/shopify-status")
async def owner_shopify_shipping_status(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    """Prove backend's DIRECT Shopify app scopes, not the ChatGPT connector.

    No admin credentials, customer data or ability to purchase labels is exposed.
    """
    async with user_connection(
        request.app.state.db_pool, user.user_id, request.state.request_id,
    ) as connection:
        await current_access_context(connection)
    client = _shipping_admin_client()
    try:
        shop = await client.probe_shop()
        scopes = await client.access_scopes()
    except ShopifyApiError as exc:
        raise HTTPException(
            status_code=503 if exc.retryable else 502,
            detail="Shopify Shipping connection could not be verified",
        ) from exc
    can_read = {"read_orders", "read_merchant_managed_fulfillment_orders"} <= scopes
    can_write = {"write_orders", "write_merchant_managed_fulfillment_orders"} <= scopes
    return jsonable_encoder({
        "store_connected": True,
        "shop": str(shop.get("name") or "Drop Rate"),
        "shop_domain": client.shop_domain,
        "api_version": client.api_version,
        "shopify_fulfilment_read_access": can_read,
        "shopify_label_write_scopes_present": can_write,
        "shopify_label_purchase_operation": "ADAPTER_BUILT_PURCHASE_DISABLED",
        "carrier_label_purchase": False,
        "dispatch_confirmation": False,
        "postage_cost_verified": False,
        "reason": (
            "No owner-scoped carrier purchase journal, verified custody, "
            "confirmed postage quote or approved live order pilot."
        ),
    })


@router.get("/to-ship/{order_item_id}/shopify")
async def owner_shopify_preflight(
    order_item_id: UUID,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    """Read live Shopify FulfillmentOrder for one provably owned physical copy."""
    async with user_connection(
        request.app.state.db_pool, user.user_id, request.state.request_id,
    ) as connection:
        access = await current_access_context(connection)
        owner_id = access["owner_id"]
        record = await connection.fetchrow(
            """
            select
              o.id as local_order_id, o.source_reference, o.status as order_status,
              i.status as physical_status,
              sol.shopify_order_id, sol.shopify_line_item_id,
              sol.shopify_variant_gid
            from tcg.order_items oi
            join tcg.orders o on o.id=oi.order_id
            join tcg.inventory_items i
              on i.id=oi.inventory_id and i.owner_id=$1
            left join tcg.shopify_order_item_links sol
              on sol.order_item_id=oi.id and sol.owner_id=$1
            where oi.id=$2 and oi.owner_id=$1 and o.source='SHOPIFY'
            """,
            owner_id, order_item_id,
        )
        if record is None:
            raise HTTPException(status_code=404, detail="Shopify order allocation not found")
        candidate = dict(record)
        if candidate["order_status"] not in {"PAID", "PARTIALLY_REFUNDED"}:
            raise HTTPException(status_code=409, detail="Order is no longer eligible for dispatch")
        local = await connection.fetch(
            """
            select
              i.status as physical_status,
              sol.shopify_order_id, sol.shopify_line_item_id,
              sol.shopify_variant_gid
            from tcg.order_items oi
            join tcg.inventory_items i
              on i.id=oi.inventory_id and i.owner_id=$1
            left join tcg.shopify_order_item_links sol
              on sol.order_item_id=oi.id and sol.owner_id=$1
            where oi.order_id=$2 and oi.owner_id=$1
            order by oi.id
            """,
            owner_id, candidate["local_order_id"],
        )
    try:
        remote_order_gid = canonical_shopify_order_gid(candidate["source_reference"])
        target_line_gid = canonical_shopify_line_gid(candidate["shopify_line_item_id"])
    except ValueError as exc:
        raise HTTPException(status_code=409, detail="Exact Shopify order allocation missing") from exc

    client = _shipping_admin_client()
    if (not candidate.get("shopify_order_id") or
            str(candidate["shopify_order_id"]) != str(candidate["source_reference"])):
        raise HTTPException(status_code=409, detail="Shopify order reference mismatch")
    try:
        result = await client.graphql(
            query=ORDER_SHIPPING_QUERY,
            variables={"orderId": remote_order_gid},
        )
    except ShopifyApiError as exc:
        raise HTTPException(
            status_code=503 if exc.retryable else 502,
            detail="Could not verify live Shopify fulfillment. Dispatch remains locked.",
        ) from exc
    remote = evaluate_remote_shipping(
        order=result.get("order"),
        local_allocations=[dict(x) for x in local],
        target_line_gid=target_line_gid,
    )
    if candidate["order_status"] != "PAID":
        remote["blockers"].insert(0, "LOCAL_PARTIAL_REFUND_REVIEW_REQUIRED")
        remote["state"] = "REVIEW_REQUIRED"
    if candidate["physical_status"] != "SOLD":
        if "PHYSICAL_INVENTORY_STATE_MISMATCH" not in remote["blockers"]:
            remote["blockers"].insert(0, "PHYSICAL_INVENTORY_STATE_MISMATCH")
        remote["state"] = "REVIEW_REQUIRED"
    return jsonable_encoder({
        "order_item_id": order_item_id,
        "order_status": candidate["order_status"],
        **remote,
        "source": "DIRECT_SHOPIFY_ADMIN_API",
    })


@router.get("/to-ship/{order_item_id}/packing-slip")
async def owner_shopify_packing_slip(
    order_item_id: UUID,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    """Authenticated seller's exact Shopify-derived packing slip, no buyer PII.

    The actual Shopify Admin packing-slip PDF template is not available through
    the official API. The browser renders this Shopify-sourced, owner-only
    pick/packing slip with no customer shipping address. The official carrier
    label must be bought separately and contains the destination address.
    """
    async with user_connection(
        request.app.state.db_pool, user.user_id, request.state.request_id,
    ) as connection:
        access = await current_access_context(connection)
        owner_id = access["owner_id"]
        selected = await connection.fetchrow(
            """
            select o.id as local_order_id, o.source_reference,
                   o.status as order_status
            from tcg.order_items oi
            join tcg.orders o on o.id=oi.order_id
            join tcg.inventory_items i on i.id=oi.inventory_id and i.owner_id=$1
            join tcg.shopify_order_item_links sol
              on sol.order_item_id=oi.id and sol.owner_id=$1
            where oi.id=$2 and oi.owner_id=$1 and o.source='SHOPIFY'
            """,
            owner_id, order_item_id,
        )
        if selected is None:
            raise HTTPException(status_code=404, detail="Your Shopify order item was not found")
        if selected["order_status"] != "PAID":
            raise HTTPException(status_code=409, detail="Order is no longer paid")
        rows = await connection.fetch(
            """
            select oi.id as order_item_id, o.status as order_status,
                   i.status as physical_status, i.inventory_code,
                   sol.shopify_order_id, sol.shopify_line_item_id
            from tcg.order_items oi
            join tcg.orders o on o.id=oi.order_id
            join tcg.inventory_items i on i.id=oi.inventory_id and i.owner_id=$1
            join tcg.shopify_order_item_links sol
              on sol.order_item_id=oi.id and sol.owner_id=$1
            where oi.owner_id=$1 and oi.order_id=$2
              and o.source='SHOPIFY'
            order by oi.id
            """,
            owner_id, selected["local_order_id"],
        )
    try:
        source_gid = canonical_shopify_order_gid(selected["source_reference"])
    except ValueError as exc:
        raise HTTPException(status_code=409, detail="Shopify order identity is missing") from exc

    client = _shipping_admin_client()
    try:
        remote = await client.graphql(
            query=ORDER_SHIPPING_QUERY, variables={"orderId": source_gid},
        )
    except ShopifyApiError as exc:
        raise HTTPException(
            status_code=503 if exc.retryable else 502,
            detail="Shopify packing slip could not be verified",
        ) from exc
    try:
        prepared = build_shopify_owner_packing_slip(
            remote_order=remote.get("order"),
            source_reference=str(selected["source_reference"]),
            owner_allocations=[dict(row) for row in rows],
        )
    except PackingSlipNotReady as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return jsonable_encoder(prepared)


@router.get("/to-ship/{order_item_id}/shipping-cost")
async def owner_shopify_shipping_cost_preview(
    order_item_id: UUID,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    """Return only the seller's ONE net auto postage charge, never internal costs.

    Buyer shipping revenue, allocation, label cost, and platform margin are
    private tcg accounting. A SECURITY DEFINER query verifies the exact
    authenticated physical owner before returning the single net charge.
    No seller has an approval action; no label purchase happens here.
    """
    async with user_connection(
        request.app.state.db_pool, user.user_id, request.state.request_id,
    ) as connection:
        access = await current_access_context(connection)
        row = await connection.fetchrow(
            """
            select o.source_reference,o.status as order_status
            from tcg.order_items oi
            join tcg.inventory_items i
              on i.id=oi.inventory_id and i.owner_id=$1
            join tcg.orders o on o.id=oi.order_id
            join tcg.shopify_order_item_links sol
              on sol.order_item_id=oi.id and sol.owner_id=$1
            where oi.id=$2 and oi.owner_id=$1 and o.source='SHOPIFY'
            """,
            access["owner_id"], order_item_id,
        )
        if row is None:
            raise HTTPException(status_code=404, detail="Your Shopify order item was not found")
        if row["order_status"] != "PAID":
            raise HTTPException(status_code=409, detail="Order cannot currently be fulfilled")
        policy = await connection.fetchrow(
            """
            select charge_policy,net_shipping_charge_minor,policy_status
            from tcg.owner_net_shopify_postage($1)
            """,
            order_item_id,
        )
        # Historic sales retain immutable older customer-shipping ledger
        # treatment. Never pretend those records use the new charging model.
        if policy is None:
            return jsonable_encoder({
                "order_item_id": order_item_id,
                "currency": "GBP",
                "source": "OWNER_NET_POSTAGE_POLICY",
                "net_shipping_charge_minor": None,
                "shipping_charge_status": "LEGACY_REVIEW_REQUIRED",
                "automatic": False,
                "purchase_allowed": False,
            })

    try:
        order_gid = canonical_shopify_order_gid(row["source_reference"])
    except ValueError as exc:
        raise HTTPException(status_code=409, detail="Shopify order reference is invalid") from exc
    try:
        live = await _shipping_admin_client().graphql(
            query=SHIPPING_CHARGES_QUERY, variables={"orderId": order_gid},
        )
    except ShopifyApiError as exc:
        raise HTTPException(
            status_code=503 if exc.retryable else 502,
            detail="Unable to verify Shopify payment; no extra charge is approved",
        ) from exc

    try:
        # Validate actual discounted/refunded Shopify delivery receipts
        # without returning these platform-only figures to Seller Hub.
        verified = shipping_charge_breakdown(
            remote_order=live.get("order"),
            source_reference_gid=order_gid,
            owner_ledger={
                "shipping_revenue_minor": 0,
                "shipping_refund_minor": 0,
                "postage_reconciled": False,
                "postage_cost_minor": 0,
            },
        )
    except ShippingCostReviewRequired as exc:
        raise HTTPException(status_code=409, detail="Shopify delivery payment requires review") from exc

    mode = str(policy["charge_policy"])
    if (
        mode == "COMPANY_FUNDED_CUSTOMER_PAID"
        and int(verified["buyer_shipping_retained_minor"]) <= 0
    ):
        raise HTTPException(status_code=409, detail="Customer-paid delivery has changed")
    if (
        mode == "AUTOMATIC_FREE_UK_TRACKED_48"
        and (
            int(verified["buyer_shipping_retained_minor"]) != 0
            or verified["service_names"] != ["Royal Mail Tracked 48"]
        )
    ):
        raise HTTPException(status_code=409, detail="Free delivery terms have changed")

    return jsonable_encoder({
        "order_item_id": order_item_id,
        "currency": "GBP",
        "source": "OWNER_NET_POSTAGE_POLICY",
        "net_shipping_charge_minor": policy["net_shipping_charge_minor"],
        "shipping_charge_status": policy["policy_status"],
        "automatic": True,
        "purchase_allowed": False,
    })
