from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from fastapi.encoders import jsonable_encoder

from .access_control import require_owner_portal_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .finance import PayoutRequestCreate, _balance_components, request_payout
from .order_status import payout_stage
from .payout_preferences import next_scheduled_at


router = APIRouter(prefix="/api/v1/owner/finance", tags=["owner-portal-finance"])


@router.get("/summary")
async def owner_finance_summary(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    access: Annotated[dict, Depends(require_owner_portal_request)],
) -> dict:
    owner_id = access["owner_id"]

    async with user_connection(
        request.app.state.db_pool,
        user.user_id,
        request.state.request_id,
    ) as connection:
        owner = await connection.fetchrow(
            "select commission_bps,owner_type from tcg.owners where id=$1",
            owner_id,
        )
        ledger = await connection.fetchrow(
            """
            select
              coalesce(sum(amount_minor)
                filter (where entry_type='SALE_REVENUE'),0)::bigint
                as sales_revenue_minor,
              coalesce(sum(amount_minor)
                filter (where entry_type='SHIPPING_REVENUE'),0)::bigint
                as shipping_revenue_minor,
              coalesce(-sum(amount_minor)
                filter (where entry_type='PLATFORM_FEE'),0)::bigint
                as platform_fees_minor,
              coalesce(-sum(amount_minor)
                filter (where entry_type='PAYMENT_FEE'),0)::bigint
                as payment_fees_minor,
              coalesce(-sum(amount_minor)
                filter (where entry_type='SHIPPING_COST'),0)::bigint
                as shipping_cost_minor,
              coalesce(-sum(amount_minor)
                filter (where entry_type='FULFILMENT_MATERIAL_COST'),0)::bigint
                as fulfilment_material_cost_minor,
              coalesce(-sum(amount_minor)
                filter (where entry_type in ('COMMISSION','COMMISSION_REVERSAL')),0)::bigint
                as commission_minor,
              coalesce(-sum(amount_minor)
                filter (where entry_type='REFUND'),0)::bigint
                as refunds_minor,
              coalesce(-sum(amount_minor)
                filter (where entry_type='SHIPPING_REFUND'),0)::bigint
                as shipping_refunds_minor,
              coalesce(sum(amount_minor)
                filter (where entry_type='ADJUSTMENT'),0)::bigint
                as adjustments_minor,
              coalesce(sum(amount_minor)
                filter (where entry_type <> 'PAYOUT'),0)::bigint
                as lifetime_owner_proceeds_minor,
              count(distinct order_item_id)
                filter (where entry_type='SALE_REVENUE')::int
                as sold_items
            from tcg.financial_ledger_entries
            where owner_id=$1
            """,
            owner_id,
        )
        reconciliation = await connection.fetchrow(
            """
            select
              count(*) filter (
                where o.source in ('SHOPIFY','EBAY','WHATNOT')
                  and (
                    rec.fees_reconciled_at is null
                    or rec.shipping_cost_reconciled_at is null
                  )
              )::int as unreconciled_sales
            from tcg.order_items oi
            join tcg.orders o on o.id=oi.order_id
            left join tcg.order_item_reconciliations rec
              on rec.order_item_id=oi.id
            where oi.owner_id=$1
            """,
            owner_id,
        )
        balances = await _balance_components(connection, owner_id)
        preference = await connection.fetchrow(
            """
            select cadence,weekday,monthly_day,fortnightly_anchor_date,timezone
            from tcg.payout_preferences
            where owner_id=$1
            """,
            owner_id,
        )
        scheduled_request = await connection.fetchrow(
            """
            select payout_code,amount_minor,currency,status,scheduled_for,requested_at
            from tcg.payout_requests
            where owner_id=$1
              and status in ('REQUESTED','APPROVED')
              and scheduled_for is not null
              and scheduled_for >= clock_timestamp()
            order by scheduled_for,requested_at,id
            limit 1
            """,
            owner_id,
        )

    preference_data = dict(preference) if preference is not None else {
        "cadence": "MANUAL",
        "weekday": None,
        "monthly_day": None,
        "fortnightly_anchor_date": None,
        "timezone": "Europe/London",
    }
    calculated_next = next_scheduled_at(
        cadence=str(preference_data["cadence"]),
        weekday=preference_data.get("weekday"),
        monthly_day=preference_data.get("monthly_day"),
        fortnightly_anchor_date=preference_data.get("fortnightly_anchor_date"),
    )
    if scheduled_request is not None:
        next_payout = {
            "scheduled_for": scheduled_request["scheduled_for"],
            "amount_minor": int(scheduled_request["amount_minor"] or 0),
            "currency": scheduled_request["currency"],
            "status": scheduled_request["status"],
            "amount_basis": "SCHEDULED_REQUEST",
            "payout_code": scheduled_request["payout_code"],
        }
    elif owner["owner_type"] == "CONSIGNOR":
        # Plan 16 account fixes: sellers are paid automatically 7 days after
        # delivery; there is no schedule to estimate.
        next_payout = {
            "scheduled_for": None,
            "amount_minor": int(balances["available_to_withdraw_minor"]),
            "currency": "GBP",
            "status": "AUTOMATIC",
            "amount_basis": "AUTOMATIC_AFTER_DELIVERY",
            "payout_code": None,
        }
    else:
        next_payout = {
            "scheduled_for": calculated_next,
            "amount_minor": int(balances["available_to_withdraw_minor"]),
            "currency": "GBP",
            "status": (
                "ESTIMATED"
                if calculated_next is not None
                else "MANUAL"
            ),
            "amount_basis": "CURRENT_AVAILABLE_BALANCE",
            "payout_code": None,
        }

    return jsonable_encoder(
        {
            "currency": "GBP",
            "commission_bps": int(owner["commission_bps"] or 0),
            "sales_revenue_minor": int(ledger["sales_revenue_minor"] or 0),
            "shipping_revenue_minor": int(ledger["shipping_revenue_minor"] or 0),
            "platform_fees_minor": int(ledger["platform_fees_minor"] or 0),
            "payment_fees_minor": int(ledger["payment_fees_minor"] or 0),
            "shipping_cost_minor": int(ledger["shipping_cost_minor"] or 0),
            "fulfilment_material_cost_minor": int(
                ledger["fulfilment_material_cost_minor"] or 0
            ),
            "commission_minor": int(ledger["commission_minor"] or 0),
            "refunds_minor": int(ledger["refunds_minor"] or 0),
            "shipping_refunds_minor": int(ledger["shipping_refunds_minor"] or 0),
            "adjustments_minor": int(ledger["adjustments_minor"] or 0),
            "lifetime_owner_proceeds_minor": int(
                ledger["lifetime_owner_proceeds_minor"] or 0
            ),
            "sold_items": int(ledger["sold_items"] or 0),
            "unreconciled_sales": int(reconciliation["unreconciled_sales"] or 0),
            "financials_complete": int(reconciliation["unreconciled_sales"] or 0) == 0,
            "pending_minor": int(balances["pending_minor"]),
            "ledger_available_minor": int(balances["ledger_available_minor"]),
            "reserved_payout_minor": int(balances["reserved_payout_minor"]),
            "available_to_withdraw_minor": int(balances["available_to_withdraw_minor"]),
            "paid_out_minor": int(balances["paid_out_minor"]),
            "next_payout": next_payout,
        }
    )


@router.get("/sales")
async def owner_sales(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    access: Annotated[dict, Depends(require_owner_portal_request)],
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> dict:
    owner_id = access["owner_id"]

    async with user_connection(
        request.app.state.db_pool,
        user.user_id,
        request.state.request_id,
    ) as connection:
        total = await connection.fetchval(
            "select count(*)::int from tcg.order_items where owner_id=$1",
            owner_id,
        )
        rows = await connection.fetch(
            """
            select
              oi.id as sale_id,
              i.inventory_code,
              p.game,
              p.name,
              p.set_name,
              p.card_number,
              p.variant,
              o.source, (select to_jsonb(sc)->>'sales_channel' from tcg.orders sc where sc.id=o.id) as sales_channel,
              o.order_number,
              o.status as order_status,
              oi.sale_price_minor,
              oi.discount_minor,
              oi.net_sale_minor,
              oi.commission_bps_snapshot,
              oi.sold_at,
              coalesce(sum(le.amount_minor)
                filter (where le.entry_type='SHIPPING_REVENUE'),0)::bigint
                as shipping_revenue_minor,
              coalesce(-sum(le.amount_minor)
                filter (where le.entry_type='PLATFORM_FEE'),0)::bigint
                as platform_fee_minor,
              coalesce(-sum(le.amount_minor)
                filter (where le.entry_type='PAYMENT_FEE'),0)::bigint
                as payment_fee_minor,
              coalesce(-sum(le.amount_minor)
                filter (where le.entry_type='SHIPPING_COST'),0)::bigint
                as shipping_cost_minor,
              coalesce(-sum(le.amount_minor)
                filter (where le.entry_type='FULFILMENT_MATERIAL_COST'),0)::bigint
                as fulfilment_material_cost_minor,
              coalesce(-sum(le.amount_minor)
                filter (where le.entry_type in ('COMMISSION','COMMISSION_REVERSAL')),0)::bigint
                as commission_minor,
              coalesce(-sum(le.amount_minor)
                filter (where le.entry_type='REFUND'),0)::bigint
                as refund_minor,
              coalesce(-sum(le.amount_minor)
                filter (where le.entry_type='SHIPPING_REFUND'),0)::bigint
                as shipping_refund_minor,
              coalesce(sum(le.amount_minor)
                filter (where le.entry_type='ADJUSTMENT'),0)::bigint
                as adjustment_minor,
              coalesce(sum(le.amount_minor),0)::bigint as owner_proceeds_minor,
              coalesce(sum(le.amount_minor)
                filter (where le.funds_status='PENDING'),0)::bigint
                as pending_minor,
              coalesce(sum(le.amount_minor)
                filter (where le.funds_status='AVAILABLE'),0)::bigint
                as available_minor,
              case
                when o.source in ('SHOPIFY','EBAY','WHATNOT')
                  then rec.fees_reconciled_at is not null
                else true
              end as fees_reconciled,
              case
                when o.source in ('SHOPIFY','EBAY','WHATNOT')
                  then rec.shipping_cost_reconciled_at is not null
                else true
              end as shipping_cost_reconciled
            from tcg.order_items oi
            join tcg.orders o on o.id=oi.order_id
            join tcg.inventory_items i on i.id=oi.inventory_id
            join tcg.catalogue_products p on p.id=i.catalogue_id
            left join tcg.financial_ledger_entries le
              on le.order_item_id=oi.id
            left join tcg.order_item_reconciliations rec
              on rec.order_item_id=oi.id
            where oi.owner_id=$1
            group by oi.id,i.id,p.id,o.id,rec.fees_reconciled_at,
                     rec.shipping_cost_reconciled_at
            order by oi.sold_at desc,oi.id
            limit $2 offset $3
            """,
            owner_id,
            limit,
            offset,
        )

    items = []
    for row in rows:
        item = dict(row)
        item["financials_complete"] = bool(
            item["fees_reconciled"] and item["shipping_cost_reconciled"]
        )
        items.append(item)

    return jsonable_encoder(
        {
            "total": int(total or 0),
            "limit": limit,
            "offset": offset,
            "items": items,
        }
    )


@router.get("/settlements")
async def owner_settlements(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    access: Annotated[dict, Depends(require_owner_portal_request)],
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> dict:
    owner_id = access["owner_id"]

    async with user_connection(
        request.app.state.db_pool,
        user.user_id,
        request.state.request_id,
    ) as connection:
        total = await connection.fetchval(
            "select count(distinct order_id)::int from tcg.order_items where owner_id=$1",
            owner_id,
        )
        rows = await connection.fetch(
            """
            with scoped_orders as (
              select
                oi.order_id,
                count(*)::int as item_count,
                bool_and(
                  case
                    when o.source in ('SHOPIFY','EBAY','WHATNOT')
                      then rec.fees_reconciled_at is not null
                    else true
                  end
                ) as fees_reconciled,
                bool_and(
                  case
                    when o.source in ('SHOPIFY','EBAY','WHATNOT')
                      then rec.shipping_cost_reconciled_at is not null
                    else true
                  end
                ) as shipping_cost_reconciled
              from tcg.order_items oi
              join tcg.orders o on o.id=oi.order_id
              left join tcg.order_item_reconciliations rec
                on rec.order_item_id=oi.id
              where oi.owner_id=$1
              group by oi.order_id
            ),
            ledger as (
              select
                order_id,
                coalesce(sum(amount_minor)
                  filter (where entry_type='SALE_REVENUE'),0)::bigint
                  as sales_revenue_minor,
                coalesce(sum(amount_minor)
                  filter (where entry_type='SHIPPING_REVENUE'),0)::bigint
                  as shipping_revenue_minor,
                coalesce(-sum(amount_minor)
                  filter (where entry_type='PLATFORM_FEE'),0)::bigint
                  as platform_fees_minor,
                coalesce(-sum(amount_minor)
                  filter (where entry_type='PAYMENT_FEE'),0)::bigint
                  as payment_fees_minor,
                coalesce(-sum(amount_minor)
                  filter (where entry_type='SHIPPING_COST'),0)::bigint
                  as shipping_cost_minor,
                coalesce(-sum(amount_minor)
                  filter (where entry_type='FULFILMENT_MATERIAL_COST'),0)::bigint
                  as fulfilment_material_cost_minor,
                coalesce(-sum(amount_minor)
                  filter (where entry_type in ('COMMISSION','COMMISSION_REVERSAL')),0)::bigint
                  as commission_minor,
                coalesce(-sum(amount_minor)
                  filter (where entry_type='REFUND'),0)::bigint
                  as refunds_minor,
                coalesce(-sum(amount_minor)
                  filter (where entry_type='SHIPPING_REFUND'),0)::bigint
                  as shipping_refunds_minor,
                coalesce(sum(amount_minor)
                  filter (where entry_type='ADJUSTMENT'),0)::bigint
                  as adjustments_minor,
                coalesce(sum(amount_minor)
                  filter (where entry_type <> 'PAYOUT'),0)::bigint
                  as owner_proceeds_minor,
                coalesce(sum(amount_minor)
                  filter (where funds_status='PENDING'),0)::bigint
                  as pending_minor,
                coalesce(sum(amount_minor)
                  filter (where funds_status='AVAILABLE'),0)::bigint
                  as available_minor
              from tcg.financial_ledger_entries
              where owner_id=$1 and order_id is not null
              group by order_id
            )
            select
              o.order_number,
              o.source, (select to_jsonb(sc)->>'sales_channel' from tcg.orders sc where sc.id=o.id) as sales_channel,
              o.status as order_status,
              o.currency,
              o.placed_at,
              so.item_count,
              so.fees_reconciled,
              so.shipping_cost_reconciled,
              coalesce(l.sales_revenue_minor,0)::bigint as sales_revenue_minor,
              coalesce(l.shipping_revenue_minor,0)::bigint as shipping_revenue_minor,
              coalesce(l.platform_fees_minor,0)::bigint as platform_fees_minor,
              coalesce(l.payment_fees_minor,0)::bigint as payment_fees_minor,
              coalesce(l.shipping_cost_minor,0)::bigint as shipping_cost_minor,
              coalesce(l.fulfilment_material_cost_minor,0)::bigint
                as fulfilment_material_cost_minor,
              coalesce(l.commission_minor,0)::bigint as commission_minor,
              coalesce(l.refunds_minor,0)::bigint as refunds_minor,
              coalesce(l.shipping_refunds_minor,0)::bigint as shipping_refunds_minor,
              coalesce(l.adjustments_minor,0)::bigint as adjustments_minor,
              coalesce(l.owner_proceeds_minor,0)::bigint as owner_proceeds_minor,
              coalesce(l.pending_minor,0)::bigint as pending_minor,
              coalesce(l.available_minor,0)::bigint as available_minor
            from scoped_orders so
            join tcg.orders o on o.id=so.order_id
            left join ledger l on l.order_id=so.order_id
            order by o.placed_at desc,o.id
            limit $2 offset $3
            """,
            owner_id,
            limit,
            offset,
        )

    items = []
    for row in rows:
        item = dict(row)
        item["financials_complete"] = bool(
            item["fees_reconciled"] and item["shipping_cost_reconciled"]
        )
        items.append(item)

    return jsonable_encoder(
        {
            "total": int(total or 0),
            "limit": limit,
            "offset": offset,
            "items": items,
        }
    )


@router.get("/payouts")
async def owner_payout_history(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    access: Annotated[dict, Depends(require_owner_portal_request)],
) -> dict:
    owner_id = access["owner_id"]

    async with user_connection(
        request.app.state.db_pool,
        user.user_id,
        request.state.request_id,
    ) as connection:
        rows = await connection.fetch(
            """
            select
              p.payout_code,
              p.amount_minor,
              p.currency,
              p.status,
              p.request_origin,
              p.scheduled_for,
              p.requested_at,
              p.resolved_at,
              e.state as execution_state
            from tcg.payout_requests p
            left join tcg.stripe_payout_executions e on e.payout_request_id=p.id
            where p.owner_id=$1
            order by p.requested_at desc
            """,
            owner_id,
        )

    # Plan 16 automation: one plain stage per payout (waiting / sending / sent).
    return jsonable_encoder({"items": [
        {**{k: v for k, v in dict(row).items() if k != "execution_state"},
         **{f"stage_{k}": v for k, v in payout_stage(row["status"], row["execution_state"]).items()}}
        for row in rows
    ]})


@router.post("/payouts", status_code=201)
async def owner_request_payout(
    payload: PayoutRequestCreate,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    access: Annotated[dict, Depends(require_owner_portal_request)],
) -> dict:
    """The seller's Withdraw button (plan 16 WP-C4.1).

    Same owner-scoped, balance-checked request as the founder dashboard uses:
    the owner row is locked and the amount is capped at AVAILABLE minus open
    requests. Drop Rate still approves every payout before Stripe is asked.
    """

    return await request_payout(payload, request, user)
