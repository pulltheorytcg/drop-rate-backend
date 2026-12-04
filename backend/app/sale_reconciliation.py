"""Confirm fees and postage for every seller's Shopify sale automatically (plan 16 automation).

Payout approval (``stripe_connect.approve_stripe_payout``) and the 7-day
release require each Shopify sale to have its fees and its postage cost
confirmed in ``tcg.order_item_reconciliations``. Before this job only the
founder could do that, and only for their own sales, so no seller could ever
be paid.

* Fees: Shopify's own transaction fees for the order, imported by the existing
  ``finance._reconcile_shopify_fees_once`` (it stays unconfirmed until Shopify
  has settled every transaction, and is retried on the next run).
* Postage: owner decision 29 Nov 2026, "Drop Rate pays" the postage label, so
  the seller's postage cost is confirmed as £0 (no ledger row); the shipping
  money the buyer paid already belongs to the platform.

eBay sales (review of PR #1204, finding E): the same postage rule applies -
Drop Rate buys the eBay label (the founder uploads it; PR #1206) and
nothing is deducted from the seller - so a seller's eBay line has its postage
confirmed as nil here too. Its fee is confirmed by ``ebay_fees.py`` from
eBay's order record, never by the Shopify fee import. The 7-day release still
waits for both, and for delivery, and never touches refunded or cancelled orders.

Whatnot sales through Whatnot's Shopify app (``orders.sales_channel='WHATNOT'``,
source SHOPIFY): postage as any Shopify sale; the fee is never taken from the
Shopify fee import (Whatnot's fee is not in Shopify's transactions) but recorded
by a founder (``whatnot_shopify_channel.record_fee``).

Shopify orders from an unknown app or a test app (``whatnot_shopify_channel``,
"Unknown and test origins"): the fee import skips them while their founder
hold is open, and opens the hold itself if the order webhook could not.

Whatnot sales through Whatnot's API: handled as eBay sales are. Postage is confirmed as nil here (the
buyer pays Whatnot for postage and nothing is deducted from the seller); the
fee is confirmed by ``whatnot_fees.py`` from Whatnot's financial report, never
by the Shopify fee import.

Sellers only (founder sales keep their manual routes). Runs as the configured
system admin; idempotent.
"""
from __future__ import annotations

import logging
from typing import Any
from uuid import UUID, uuid4

from fastapi import HTTPException

from .access_control import require_platform_admin
from .db import user_connection
from .finance import _reconcile_shopify_fees_once
from .whatnot_shopify_channel import origin_hold_state

log = logging.getLogger(__name__)

POSTAGE_SOURCE = "DROP_RATE_PAYS_POSTAGE"

UNCONFIRMED_SQL = """
select oi.id as order_item_id, oi.order_id, oi.owner_id, o.source, (select to_jsonb(sc)->>'sales_channel' from tcg.orders sc where sc.id=o.id) as sales_channel,
       o.source_reference, o.order_number,
       (select to_jsonb(sc)->>'origin_source_name' from tcg.orders sc where sc.id=o.id) as origin_source_name,
       (select to_jsonb(sc)->>'origin_app_id' from tcg.orders sc where sc.id=o.id) as origin_app_id,
       rec.fees_reconciled_at is not null as fees_done,
       rec.shipping_cost_reconciled_at is not null as postage_done
from tcg.order_items oi
join tcg.orders o on o.id=oi.order_id and o.source in ('SHOPIFY','EBAY','WHATNOT')
join tcg.owners w on w.id=oi.owner_id and w.owner_type='CONSIGNOR'
left join tcg.order_item_reconciliations rec on rec.order_item_id=oi.id
where (rec.order_item_id is null or rec.shipping_cost_reconciled_at is null
       -- eBay and Whatnot fees are confirmed by ebay_fees.py / whatnot_fees.py,
       -- not here: those lines are only picked up while postage is unconfirmed.
       or (o.source='SHOPIFY' and (select to_jsonb(sc)->>'sales_channel' from tcg.orders sc where sc.id=o.id) is null and rec.fees_reconciled_at is null))
  and o.placed_at > now() - interval '120 days'
order by o.placed_at, oi.id
limit $1
"""


async def confirm_postage(connection: Any, item: Any) -> bool:
    """Confirm the seller's postage cost as nil (Drop Rate pays). Returns True if newly confirmed."""

    row = await connection.fetchval(
        """
        insert into tcg.order_item_reconciliations(order_item_id,order_id,owner_id,
          shipping_cost_reconciled_at,shipping_cost_source)
        values($1,$2,$3,clock_timestamp(),$4)
        on conflict(order_item_id) do update
          set shipping_cost_reconciled_at=clock_timestamp(),shipping_cost_source=$4,
              updated_at=clock_timestamp(),version=tcg.order_item_reconciliations.version+1
          where tcg.order_item_reconciliations.shipping_cost_reconciled_at is null
        returning 1
        """,
        item["order_item_id"], item["order_id"], item["owner_id"], POSTAGE_SOURCE,
    )
    return bool(row)


async def reconcile_sales(pool: Any, actor_user_id: UUID, request_id: str | None = None, *,
                          limit: int = 50) -> dict[str, int]:
    request_id = request_id or f"sale-reconcile:{uuid4()}"
    async with user_connection(pool, actor_user_id, request_id) as connection:
        await require_platform_admin(connection)
        items = await connection.fetch(UNCONFIRMED_SQL, limit)
    counts = {"checked": len(items), "postage_confirmed": 0, "fees_confirmed": 0, "fees_waiting": 0,
              "fees_blocked": 0, "fees_held": 0}
    for item in items:
        if not item["postage_done"]:
            async with user_connection(pool, actor_user_id, request_id) as connection:
                await require_platform_admin(connection)
                counts["postage_confirmed"] += await confirm_postage(connection, item)
        # A Whatnot sale through Shopify has no Whatnot fee in Shopify's transactions: a founder
        # records it (whatnot_shopify_channel.record_fee) and release waits until then.
        if item["fees_done"] or item["source"] != "SHOPIFY" or item["sales_channel"] is not None:
            continue
        # An order from an unknown or test app is held until a founder checks it; importing its
        # fees would start the 7-day release.
        async with user_connection(pool, actor_user_id, request_id) as connection:
            await require_platform_admin(connection)
            state = await origin_hold_state(
                connection, order_id=item["order_id"], order_reference=str(item["source_reference"]),
                order_number=item["order_number"], source_name=item["origin_source_name"],
                app_id=item["origin_app_id"])
        if state == "HELD":
            counts["fees_held"] += 1
            continue
        try:
            result = await _reconcile_shopify_fees_once(
                pool=pool, user_id=actor_user_id, request_id=request_id,
                order_id=item["order_id"], owner_id=item["owner_id"])
        except HTTPException as exc:
            counts["fees_blocked"] += 1
            log.warning("SALE_FEES_BLOCKED order_item_id=%s status=%s", item["order_item_id"], exc.status_code)
            continue
        if result.get("fees_complete"):
            counts["fees_confirmed"] += 1
        else:
            counts["fees_waiting"] += 1
    return counts
