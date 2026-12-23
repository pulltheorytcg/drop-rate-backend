"""Record "posted" for sold eBay cards from eBay's own shipping record (owner decision 23 Dec 2026).

A sold eBay card stayed on the seller's "to post" list until someone marked it
by hand. eBay already holds the shipment for the exact order line (shipped
date, carrier, tracking number) once the seller buys an eBay label or enters
tracking there. This module reads that record and writes the same posting row
a hand confirmation would, once per order item. From there the existing rule
takes over: delivered is assumed 5 days after posting unless a founder records
it earlier (``order_labels.refresh_ebay_deliveries``).

Reads eBay only; never writes to eBay. Fails closed: an order whose shipping
record cannot be read, or that does not name the exact line, is left waiting.
Off unless ``TCG_EBAY_POSTED_DETECT_ENABLED=true``.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from .access_control import require_platform_admin
from .db import user_connection
from .ebay_sell_client import EbayApiError
from .ebay_seller_connection import seller_client
from .settings import _failsafe_boolean, get_settings

log = logging.getLogger(__name__)

TRACKING_RE = re.compile(r"[A-Za-z0-9 -]{6,40}")  # the table's own check

AWAITING_EBAY_POSTING_SQL = """
select oi.id as order_item_id, oi.owner_id, o.placed_at,
       eol.ebay_order_id, eol.ebay_line_item_id,
       coalesce(i.source_record->'quick_sell'->>'who_posts','SELF') as who_posts
from tcg.order_items oi
join tcg.orders o on o.id=oi.order_id and o.source='EBAY' and o.status in ('PAID','PARTIALLY_REFUNDED')
join tcg.inventory_items i on i.id=oi.inventory_id and i.owner_id=oi.owner_id and i.status='SOLD'
join tcg.ebay_order_item_links eol
  on eol.order_item_id=oi.id and eol.owner_id=oi.owner_id and eol.ebay_order_id=o.source_reference
left join tcg.order_item_fulfilments f on f.order_item_id=oi.id
where f.order_item_id is null and o.placed_at > now() - interval '90 days'
order by o.placed_at, oi.id
limit $1
"""


def enabled() -> bool:
    return _failsafe_boolean("TCG_EBAY_POSTED_DETECT_ENABLED", False)


def _time(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else None


def line_shipment(fulfilments: Any, line_item_id: str) -> dict[str, Any] | None:
    """The earliest eBay shipment that names this exact order line, or None.

    A shipment with no readable shipped date is not evidence of posting.
    """
    if not isinstance(fulfilments, list):
        return None
    found: list[dict[str, Any]] = []
    for row in fulfilments:
        if not isinstance(row, dict) or not isinstance(row.get("lineItems"), list):
            continue
        if not any(isinstance(line, dict) and str(line.get("lineItemId") or "").strip() == line_item_id
                   for line in row["lineItems"]):
            continue
        shipped = _time(row.get("shippedDate"))
        if shipped is None:
            continue
        tracking = str(row.get("shipmentTrackingNumber") or row.get("trackingNumber") or "").strip()
        carrier = str(row.get("shippingCarrierCode") or "").strip()
        found.append({
            "shipped_at": shipped,
            "tracking_number": tracking if TRACKING_RE.fullmatch(tracking) else None,
            "carrier": carrier if 0 < len(carrier) <= 100 else None,
        })
    return min(found, key=lambda row: row["shipped_at"]) if found else None


async def detect_posted_from_ebay(pool: Any, actor_user_id: UUID, request_id: str, *, limit: int = 50,
                                  now: datetime | None = None) -> dict[str, int]:
    """One posting row per shipped eBay order item (``on conflict do nothing``), as the system admin."""
    counts = {"waiting": 0, "posted": 0, "unavailable": 0}
    if not enabled():
        return counts
    async with user_connection(pool, actor_user_id, request_id) as connection:
        await require_platform_admin(connection)
        waiting = await connection.fetch(AWAITING_EBAY_POSTING_SQL, limit)
    counts["waiting"] = len(waiting)
    now = now or datetime.now(timezone.utc)
    settings = get_settings()
    shipments: dict[tuple[str, str], Any] = {}
    for item in waiting:
        line_id = str(item["ebay_line_item_id"] or "").strip()
        order_id = str(item["ebay_order_id"] or "").strip()
        if not line_id or not order_id:
            counts["unavailable"] += 1
            continue
        key = (str(item["owner_id"]), order_id)
        if key not in shipments:
            try:
                client, _effective = await seller_client(pool, settings, owner_id=item["owner_id"])
                shipments[key] = await client.get_shipping_fulfillments(order_id)
            except (EbayApiError, RuntimeError, ValueError) as exc:
                log.warning("EBAY_POSTING_READ_FAILED type=%s", type(exc).__name__)
                shipments[key] = None
        if shipments[key] is None:
            counts["unavailable"] += 1
            continue
        shipment = line_shipment(shipments[key], line_id)
        if shipment is None:
            continue
        posted_at = min(max(shipment["shipped_at"], item["placed_at"]), now)
        async with user_connection(pool, actor_user_id, request_id) as connection:
            await require_platform_admin(connection)
            row = await connection.fetchrow(
                """insert into tcg.order_item_fulfilments(order_item_id,owner_id,who_posted,carrier,tracking_number,
                     tracking_source,posted_at,created_by_user_id)
                   values($1,$2,$3,$4,$5,$6,$7,$8)
                   on conflict (order_item_id) do nothing
                   returning order_item_id""",
                item["order_item_id"], item["owner_id"],
                "DROP_RATE" if item["who_posts"] == "DROP_RATE" else "SELF",
                shipment["carrier"], shipment["tracking_number"],
                # The tracking was entered on eBay by whoever posted; the table has no 'EBAY' source.
                "SELLER" if shipment["tracking_number"] else None,
                posted_at, actor_user_id,
            )
        if row is not None:
            counts["posted"] += 1
    return counts
