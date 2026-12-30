"""Plain-English order, delivery, money and payout stages for the screens (plan 16 automation).

The posting/tracking/release/payout jobs already run on their own; this module
only reads their records and turns them into one stage per card that a seller
or founder can understand at a glance:

* delivery: Waiting to post -> Posted -> In transit -> Out for delivery ->
  Delivered (or a carrier problem);
* money: Waiting for delivery -> Held for 7 days (available on <date>) ->
  Available (paid out automatically) / Refunded;
* payout: Waiting for approval -> Sending -> Sent -> Paid (or not sent / rejected).

It also serves the founder's order overview (all sellers) at
``GET /api/v1/fulfilment/admin/orders``. No buyer details are ever read.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Annotated, Any, Mapping

from fastapi import APIRouter, Depends, Query, Request
from fastapi.encoders import jsonable_encoder

from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .funds_release import RELEASE_AFTER_DAYS
from .posting_rules import CARRIER_PROBLEM_STATUSES, UNTRACKED_INSTRUCTION, is_untracked_post, post_by
from .untracked_postage import untracked_order_items

admin_router = APIRouter(prefix="/api/v1/fulfilment/admin", tags=["founder-fulfilment"])

TIMELINE_LIMIT = 12

CARRIER_LABELS = {
    "LABEL_PURCHASED": "Label bought",
    "LABEL_PRINTED": "Label printed",
    "CONFIRMED": "Posted",
    "IN_TRANSIT": "In transit",
    "OUT_FOR_DELIVERY": "Out for delivery",
    "ATTEMPTED_DELIVERY": "Delivery attempted",
    "READY_FOR_PICKUP": "Waiting at a collection point",
    "PICKED_UP": "Collected",
    "DELIVERED": "Delivered",
    "NOT_DELIVERED": "Not delivered",
    "DELAYED": "Delayed",
    "FAILURE": "Delivery problem",
    "CANCELED": "Label cancelled",
    "LABEL_VOIDED": "Label cancelled",
}

PROBLEM_CODES = ("SHOPIFY_ORDER_PRICE_MISMATCH", "DELIVERY_PROBLEM", "SELLER_BALANCE_NEGATIVE",
                 "SHOPIFY_ORDER_NOT_RECORDED")


def carrier_label(status: str | None) -> str | None:
    if not status:
        return None
    return CARRIER_LABELS.get(status, status.replace("_", " ").capitalize())


def delivery_stage(row: Mapping[str, Any]) -> dict[str, Any]:
    """One delivery stage for a sold card."""

    carrier_status = row.get("carrier_status")
    if row.get("delivered_at"):
        how = {"ASSUMED": "assumed 5 days after posting", "FOUNDER": "confirmed by Drop Rate"}.get(
            str(row.get("delivered_source") or ""), "confirmed by the carrier")
        return {"stage": "DELIVERED", "label": "Delivered", "detail": how, "problem": False}
    if not row.get("posted_at"):
        return {"stage": "NOT_POSTED", "label": "Waiting to be posted", "detail": None, "problem": False}
    if carrier_status in CARRIER_PROBLEM_STATUSES:
        return {"stage": "PROBLEM", "label": carrier_label(carrier_status),
                "detail": "Drop Rate has been told and will sort it out.", "problem": True}
    if carrier_status == "OUT_FOR_DELIVERY":
        return {"stage": "OUT_FOR_DELIVERY", "label": "Out for delivery", "detail": None, "problem": False}
    if carrier_status in {"IN_TRANSIT", "PICKED_UP"}:
        return {"stage": "IN_TRANSIT", "label": "In transit", "detail": None, "problem": False}
    if is_untracked_post(row):
        return {"stage": "POSTED", "label": "Posted", "problem": False,
                "detail": "Untracked post, so there are no delivery updates. "
                          "It counts as delivered 5 days after posting."}
    detail = None if row.get("tracking_number") else "Tracking will appear when the label is scanned."
    return {"stage": "POSTED", "label": "Posted", "detail": detail, "problem": False}


def money_stage(row: Mapping[str, Any], now: datetime | None = None) -> dict[str, Any]:
    """Where the seller's money for one card is."""

    now = now or datetime.now(timezone.utc)
    if str(row.get("order_status") or "").upper() in {"REFUNDED", "CANCELLED"}:
        return {"stage": "REFUNDED", "label": "Refunded to the buyer", "available_on": None}
    if row.get("released"):
        return {"stage": "AVAILABLE", "label": "Available – paid out automatically", "available_on": None}
    delivered_at = row.get("delivered_at")
    if not isinstance(delivered_at, datetime):
        return {"stage": "WAITING_DELIVERY", "label": "Held until 7 days after delivery", "available_on": None}
    available_on = (delivered_at + timedelta(days=RELEASE_AFTER_DAYS)).date()
    if available_on <= now.date():
        return {"stage": "RELEASING", "label": "Being released (fees being confirmed)", "available_on": available_on}
    return {"stage": "HELD", "label": f"Available on {_day_label(available_on)}", "available_on": available_on}


def payout_stage(status: str | None, execution_state: str | None) -> dict[str, str]:
    """One payout stage a seller can understand."""

    status = str(status or "").upper()
    state = str(execution_state or "").upper()
    if status == "PAID" or state in {"TRANSFERRED", "PAYOUT_PENDING", "PAID"}:
        return {"stage": "SENT", "label": "Sent to your Stripe account"}
    if status == "APPROVED":
        if state == "FAILED":
            return {"stage": "NOT_SENT", "label": "Approved – sending failed, Drop Rate will retry"}
        return {"stage": "SENDING", "label": "Approved – sending"}
    if status == "REQUESTED":
        return {"stage": "WAITING_APPROVAL", "label": "Waiting for Drop Rate to approve"}
    if status == "REJECTED":
        return {"stage": "REJECTED", "label": "Not approved"}
    if status == "CANCELLED":
        return {"stage": "CANCELLED", "label": "Cancelled"}
    return {"stage": status or "UNKNOWN", "label": status.capitalize() or "Unknown"}


def _day_label(day: Any) -> str:
    return f"{day.day} {day:%b}" if hasattr(day, "strftime") else ""


def card_status(row: Mapping[str, Any], events: list[Mapping[str, Any]] | None = None,
                now: datetime | None = None) -> dict[str, Any]:
    """Delivery + money + timeline for one card (shared by seller and founder screens)."""

    money = money_stage(row, now)
    timeline = [
        {"status": e["status"], "label": carrier_label(e["status"]), "happened_at": e["happened_at"]}
        for e in sorted(events or [], key=lambda e: e["happened_at"], reverse=True)[:TIMELINE_LIMIT]
    ]
    return {
        "delivery": delivery_stage(row),
        "carrier_status": row.get("carrier_status"),
        "carrier_status_label": carrier_label(row.get("carrier_status")),
        "estimated_delivery_at": row.get("estimated_delivery_at"),
        "money": money,
        "timeline": timeline,
    }


async def tracking_events(connection: Any, order_item_ids: list[Any]) -> dict[Any, list[dict[str, Any]]]:
    """Carrier events for the given cards (RLS limits sellers to their own)."""

    if not order_item_ids:
        return {}
    rows = await connection.fetch(
        """select order_item_id,status,happened_at from tcg.order_item_tracking_events
           where order_item_id = any($1::uuid[]) order by happened_at desc""",
        order_item_ids,
    )
    grouped: dict[Any, list[dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(row["order_item_id"], []).append(dict(row))
    return grouped


RELEASED_SQL = """exists(select 1 from tcg.financial_ledger_entries le
                         where le.source_key='release:'||oi.id::text||':available')"""

ADMIN_ORDERS_SQL = f"""
select oi.id as order_item_id, oi.owner_id, w.display_name as seller_name, w.owner_type,
       o.order_number, o.status as order_status, o.placed_at, oi.net_sale_minor, o.source, (select to_jsonb(sc)->>'sales_channel' from tcg.orders sc where sc.id=o.id) as sales_channel,
       i.inventory_code, p.name as card_name, p.set_name, p.card_number,
       coalesce(i.source_record->'quick_sell'->>'who_posts','SELF') as who_posts,
       f.posted_at, f.carrier, f.tracking_number, f.tracking_url, f.delivered_at, f.delivered_source,
       f.carrier_status, f.estimated_delivery_at,
       {RELEASED_SQL} as released,
       exists(select 1 from tcg.order_item_reconciliations rec
              where rec.order_item_id=oi.id and rec.fees_reconciled_at is not null) as fees_reconciled,
       array(select a.code from tcg.action_required_items a
             where a.status='OPEN' and a.code = any($3::text[])
               and a.metadata->>'order_item_id' = oi.id::text) as problems
from tcg.order_items oi
join tcg.orders o on o.id=oi.order_id and o.source in ('SHOPIFY','EBAY','WHATNOT')
join tcg.owners w on w.id=oi.owner_id
left join tcg.inventory_items i on i.id=oi.inventory_id
left join tcg.catalogue_products p on p.id=i.catalogue_id
left join tcg.order_item_fulfilments f on f.order_item_id=oi.id
where ($4::text = 'ALL'
       or ($4 = 'OPEN' and o.status in ('PAID','PARTIALLY_REFUNDED') and not {RELEASED_SQL})
       or ($4 = 'TO_POST' and o.status in ('PAID','PARTIALLY_REFUNDED') and f.posted_at is null)
       or ($4 = 'PROBLEMS' and (f.carrier_status = any($5::text[]) or exists(
            select 1 from tcg.action_required_items a where a.status='OPEN' and a.code = any($3::text[])
              and a.metadata->>'order_item_id' = oi.id::text))))
order by o.placed_at desc, oi.id
limit $1 offset $2
"""


def admin_order_row(record: Mapping[str, Any], events: list[Mapping[str, Any]] | None,
                    now: datetime | None = None) -> dict[str, Any]:
    status = card_status(record, events, now)
    placed_at = record.get("placed_at")
    deadline = post_by(placed_at) if isinstance(placed_at, datetime) else None
    posted = record.get("posted_at") is not None
    open_order = str(record.get("order_status") or "").upper() in {"PAID", "PARTIALLY_REFUNDED"}
    untracked = is_untracked_post(record)
    return {
        "order_item_id": record["order_item_id"],
        "owner_id": record["owner_id"],
        "seller_name": record["seller_name"],
        "is_founder_stock": record.get("owner_type") == "FOUNDER",
        "order_number": record["order_number"],
        "order_status": record["order_status"],
        "placed_at": placed_at,
        "net_sale_minor": record["net_sale_minor"],
        "inventory_code": record["inventory_code"],
        "card_name": record["card_name"],
        "set_name": record["set_name"],
        "card_number": record["card_number"],
        "who_posts": "DROP_RATE" if record.get("who_posts") == "DROP_RATE" else "SELF",
        "post_by": deadline,
        "post_overdue": bool(deadline and open_order and not posted
                             and (now or datetime.now(timezone.utc)).date() > deadline),
        "posting": {
            "posted_at": record.get("posted_at"),
            "carrier": record.get("carrier"),
            "tracking_number": record.get("tracking_number"),
            "tracking_url": record.get("tracking_url"),
            "delivered_at": record.get("delivered_at"),
            "delivered_source": record.get("delivered_source"),
        },
        "problems": list(record.get("problems") or []),
        # Sold on Whatnot through Whatnot's Shopify app: money waits for the founder to record Whatnot's fee.
        "sales_channel": record.get("sales_channel"),
        "can_record_whatnot_fee": bool(open_order and record.get("sales_channel") == "WHATNOT"
                                       and not record.get("fees_reconciled")),
        "can_mark_posted": open_order and not posted,
        "can_add_tracking": open_order and posted and not record.get("tracking_number") and not untracked,
        "can_mark_delivered": open_order and posted and not record.get("delivered_at"),
        **status,
        **({"untracked_postage": True, "posting_instruction": UNTRACKED_INSTRUCTION} if untracked else {}),
    }


@admin_router.get("/orders")
async def founder_orders(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    view: str = Query(default="OPEN", pattern="^(OPEN|TO_POST|PROBLEMS|ALL)$"),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    """Every seller's sold cards with delivery, money and problems (Founder HQ)."""

    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        rows = await connection.fetch(ADMIN_ORDERS_SQL, limit, offset, list(PROBLEM_CODES), view,
                                      sorted(CARRIER_PROBLEM_STATUSES))
        events = await tracking_events(connection, [r["order_item_id"] for r in rows])
        # eBay sales: the uploaded postage label (order_labels.py).
        from .order_labels import label_view, labels_for_rows
        labels_ready, labels = await labels_for_rows(connection, rows)
    # Buyer chose untracked postage (default OFF: reads nothing and marks nothing).
    untracked = await untracked_order_items(request.app.state.db_pool, request.state.request_id,
                                            [r["order_item_id"] for r in rows if r["source"] == "SHOPIFY"])
    rows = [{**dict(r), "untracked_postage": True} if r["order_item_id"] in untracked else r for r in rows]
    now = datetime.now(timezone.utc)
    return jsonable_encoder({
        "view": view, "limit": limit, "offset": offset,
        "items": [{**admin_order_row(dict(r), events.get(r["order_item_id"]), now),
                   **label_view(dict(r), labels.get(r["order_item_id"]), labels_ready=labels_ready, founder=True)}
                  for r in rows],
    })
