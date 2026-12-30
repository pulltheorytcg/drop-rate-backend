"""Tell Shopify an untracked order line was posted, so the buyer gets the dispatch email.

Owner decision 30 Dec 2026 (``TCG_UNTRACKED_POSTAGE_ENABLED``, default off). Tracked orders are
marked sent in Shopify when their label is bought; an untracked order has no label, so nothing
told the buyer it was on its way. After such a line is recorded as posted, this marks exactly
that line fulfilled in Shopify with the customer notified.

Rules:
* exact line only: the fulfilment order line whose ``lineItem.id`` is the sold line, and only
  when exactly one unit of it is still open. Anything else is left alone and reported;
* idempotent: a line with nothing left open (already marked sent, by us or by hand) is skipped,
  so a retry or a double tap writes nothing;
* never raises and never undoes the posting record: Shopify being away leaves the order as it
  is in Shopify and is logged for the founders to mark by hand;
* no tracking number is sent or invented. Only the carrier name is given.
"""
from __future__ import annotations

import logging
from typing import Any

from .shopify_client import ShopifyApiError
from .shopify_shipping_labels import canonical_shopify_line_gid, canonical_shopify_order_gid

log = logging.getLogger(__name__)

CARRIER = "Royal Mail"
OPEN_STATUSES = frozenset({"OPEN", "IN_PROGRESS"})

OPEN_LINES_QUERY = """
query DropRateUntrackedOpenLines($id: ID!) {
  order(id: $id) {
    id
    fulfillmentOrders(first: 20) {
      nodes {
        id
        status
        lineItems(first: 50) { nodes { id remainingQuantity lineItem { id } } }
      }
    }
  }
}
"""

MARK_SENT_MUTATION = """
mutation DropRateUntrackedMarkSent($fulfillment: FulfillmentInput!) {
  fulfillmentCreate(fulfillment: $fulfillment) {
    fulfillment { id }
    userErrors { field message }
  }
}
"""


def open_line(order: Any, line_gid: str) -> tuple[str, dict[str, Any] | None]:
    """("FOUND", {fulfilment order, line}) for the one open unit of ``line_gid``; else a reason.

    Pure. "NOTHING_OPEN" means the line has no unit left to send (already marked sent).
    "AMBIGUOUS" means more than one open unit or more than one open place for it: left alone.
    """
    if not isinstance(order, dict):
        return "UNREADABLE", None
    found: list[dict[str, Any]] = []
    for fo in ((order.get("fulfillmentOrders") or {}).get("nodes")) or []:
        if not isinstance(fo, dict) or fo.get("status") not in OPEN_STATUSES:
            continue
        for line in ((fo.get("lineItems") or {}).get("nodes")) or []:
            if not isinstance(line, dict) or (line.get("lineItem") or {}).get("id") != line_gid:
                continue
            remaining = line.get("remainingQuantity")
            if type(remaining) is not int or remaining < 0:
                return "UNREADABLE", None
            if remaining:
                found.append({"fulfillment_order_gid": fo.get("id"), "line_gid": line.get("id"),
                              "remaining": remaining})
    if not found:
        return "NOTHING_OPEN", None
    if len(found) != 1 or found[0]["remaining"] != 1:
        return "AMBIGUOUS", None
    target = found[0]
    if not str(target["fulfillment_order_gid"] or "").startswith("gid://shopify/FulfillmentOrder/") \
            or not str(target["line_gid"] or "").startswith("gid://shopify/FulfillmentOrderLineItem/"):
        return "UNREADABLE", None
    return "FOUND", target


async def mark_sent(client: Any, order_reference: str | None, line_reference: str | None) -> dict[str, Any]:
    """Mark one untracked line sent in Shopify. Returns {"state", "shopify_fulfillment_gid"}; never raises."""
    result: dict[str, Any] = {"state": "UNAVAILABLE", "shopify_fulfillment_gid": None}
    try:
        if client is None:
            return result
        order_gid = canonical_shopify_order_gid(order_reference)
        line_gid = canonical_shopify_line_gid(line_reference)
        data = await client.graphql(query=OPEN_LINES_QUERY, variables={"id": order_gid})
        state, target = open_line((data or {}).get("order"), line_gid)
        if target is None:
            result["state"] = state
            return result
        sent = await client.graphql(query=MARK_SENT_MUTATION, variables={"fulfillment": {
            "notifyCustomer": True,
            "trackingInfo": {"company": CARRIER},
            "lineItemsByFulfillmentOrder": [{
                "fulfillmentOrderId": target["fulfillment_order_gid"],
                "fulfillmentOrderLineItems": [{"id": target["line_gid"], "quantity": 1}],
            }],
        }})
        payload = (sent or {}).get("fulfillmentCreate") or {}
        gid = str((payload.get("fulfillment") or {}).get("id") or "")
        if payload.get("userErrors") or not gid.startswith("gid://shopify/Fulfillment/"):
            result["state"] = "REFUSED"
            return result
        return {"state": "SENT", "shopify_fulfillment_gid": gid}
    except (ValueError, TypeError, ShopifyApiError) as exc:
        log.warning("UNTRACKED_DISPATCH_UNAVAILABLE type=%s", type(exc).__name__)
        return result
