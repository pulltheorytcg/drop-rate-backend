"""Founder reconciliation: every sold unit with the owner it was allocated to (owner requirement, 4 Dec 2026).

"There will be overlap in the cards sellers own; we need to be 100% sure the
sale of any card goes to the right owner it is allocated to."

How a Shopify sale is allocated today (``shopify_pipeline._select_order_units``):
copies of one printing, language and condition at the same Store Price may
share one Shopify product (a pool, SKU ``DRP-...``) across owners. Each copy
keeps its own link row, owner and ``allocation_priority``. An order line takes
the PUBLISHED, APPROVED and FOR_SALE copies on that variant in the order
``allocation_priority, linked_at, inventory_id``, so the copy that joined the
pool first sells first. The sold copy's ``owner_id`` is written on the order
item and on every ledger line for it. A refund reverses the copies recorded
on that order line, first allocated first; it never re-allocates.

This report checks the outcome; it changes nothing. One row per sold unit:
order, line, copy, the copy's owner and the owners of its ledger lines, with
these flags:

* ``LEDGER_OWNER_MISMATCH``: a ledger line for the unit belongs to another owner;
* ``COPY_OWNER_CHANGED``: the copy's current owner is not the owner credited;
* ``NO_SHOPIFY_ALLOCATION``: a Shopify sale with no recorded line allocation;
* ``NO_SALE_LINE``: no SALE_REVENUE line for a unit sold above zero.

Plus every Shopify order webhook that failed and was never processed later
(a paid card that was not recorded at all, so no owner was credited), and
every paid line Drop Rate does not manage (``UNMANAGED_LINE``: a product made
by hand in Shopify or listed on another channel; credited to nobody, raised
to the founder by ``shopify_pipeline.flag_unmanaged_lines``).
"""
from __future__ import annotations

from typing import Annotated, Any
from uuid import uuid4

from fastapi import APIRouter, Depends, Query, Request

from .access_control import require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection

UNITS_SQL = """
select o.source, o.order_number, o.source_reference as order_reference, o.status as order_status,
       oi.id as order_item_id, oi.sold_at, oi.net_sale_minor,
       i.inventory_code, oi.owner_id as credited_owner_id, w.display_name as credited_owner,
       w.owner_type as credited_owner_type, i.owner_id as copy_owner_id,
       soil.shopify_line_item_id, soil.allocation_index, soil.shopify_variant_gid,
       coalesce((select array_agg(distinct le.owner_id::text order by le.owner_id::text)
                 from tcg.financial_ledger_entries le where le.order_item_id=oi.id), '{}') as ledger_owner_ids,
       exists(select 1 from tcg.financial_ledger_entries le
              where le.order_item_id=oi.id and le.entry_type='SALE_REVENUE') as has_sale_line
from tcg.order_items oi
join tcg.orders o on o.id=oi.order_id
join tcg.inventory_items i on i.id=oi.inventory_id
join tcg.owners w on w.id=oi.owner_id
left join tcg.shopify_order_item_links soil on soil.order_item_id=oi.id
where oi.sold_at > now() - make_interval(days => $1)
order by oi.sold_at, o.source_reference, soil.shopify_line_item_id, soil.allocation_index, oi.id
"""

UNRECORDED_SQL = """
select e.topic, e.resource_id as order_reference, e.error_code, e.received_at
from tcg.shopify_webhook_events e
where e.status='FAILED' and e.topic in ('orders/paid','orders/create')
  and e.received_at > now() - make_interval(days => $1)
  and not exists(select 1 from tcg.shopify_webhook_events later
                 where later.resource_id=e.resource_id and later.topic=e.topic
                   and later.status='PROCESSED' and later.received_at>=e.received_at)
  and not exists(select 1 from tcg.orders o where o.source='SHOPIFY' and o.source_reference=e.resource_id)
order by e.received_at
"""


UNMANAGED_SQL = """
select a.status, a.created_at, a.metadata->>'shopify_order_id' as order_reference,
       a.metadata->>'order_number' as order_number, a.metadata->>'shopify_line_item_id' as line_item_id,
       a.metadata->>'sku' as sku, a.metadata->>'title' as title, a.metadata->>'quantity' as quantity,
       a.metadata->>'origin_source_name' as origin_source_name, a.metadata->>'origin_app_id' as origin_app_id,
       (a.metadata->>'whole_order')::boolean as whole_order
from tcg.action_required_items a
where a.code='SHOPIFY_UNMANAGED_ORDER_LINE' and a.created_at > now() - make_interval(days => $1)
order by a.created_at
"""


def unit_flags(row: dict[str, Any]) -> list[str]:
    flags = []
    credited = str(row["credited_owner_id"])
    if any(owner != credited for owner in (row.get("ledger_owner_ids") or [])):
        flags.append("LEDGER_OWNER_MISMATCH")
    if str(row["copy_owner_id"]) != credited:
        flags.append("COPY_OWNER_CHANGED")
    if row["source"] == "SHOPIFY" and row.get("shopify_line_item_id") is None:
        flags.append("NO_SHOPIFY_ALLOCATION")
    if int(row.get("net_sale_minor") or 0) > 0 and not row.get("has_sale_line"):
        flags.append("NO_SALE_LINE")
    return flags


async def ownership_report(connection, *, days: int = 90) -> dict[str, Any]:
    units = []
    for record in await connection.fetch(UNITS_SQL, days):
        row = dict(record)
        row["flags"] = unit_flags(row)
        units.append(row)
    unrecorded = [dict(r) for r in await connection.fetch(UNRECORDED_SQL, days)]
    unmanaged = [{**dict(r), "flags": ["UNMANAGED_LINE"]} for r in await connection.fetch(UNMANAGED_SQL, days)]
    return {"days": days, "units": units, "flagged": [u for u in units if u["flags"]],
            "unrecorded_orders": unrecorded, "unmanaged_lines": unmanaged,
            "ok": (not any(u["flags"] for u in units) and not unrecorded
                   and not any(u["status"] == "OPEN" for u in unmanaged))}


router = APIRouter(tags=["finance"])


@router.get("/api/v1/founder/sales/ownership", dependencies=[Depends(require_platform_admin_request)])
async def sale_ownership(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)],
                         days: int = Query(default=90, ge=1, le=730)) -> dict:
    """Every sold unit with its credited owner, and anything that does not reconcile."""
    request_id = getattr(request.state, "request_id", None) or f"sale-ownership:{uuid4()}"
    async with user_connection(request.app.state.db_pool, user.user_id, request_id) as connection:
        await require_platform_admin(connection)
        report = await ownership_report(connection, days=days)
    for unit in report["units"]:
        for key in ("order_item_id", "credited_owner_id", "copy_owner_id"):
            unit[key] = str(unit[key])
        unit["sold_at"] = unit["sold_at"].isoformat() if unit.get("sold_at") else None
    for row in report["unrecorded_orders"]:
        row["received_at"] = row["received_at"].isoformat() if row.get("received_at") else None
    for row in report["unmanaged_lines"]:
        row["created_at"] = row["created_at"].isoformat() if row.get("created_at") else None
    return report
