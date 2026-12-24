"""Shopify-bought labels (#1205) next to eBay uploaded labels (#1206) on the "to ship" list.

With the Shopify labels switch OFF the response must be exactly what ``main``
produced before #1205 merged: ``MAIN_RESPONSE`` below was captured by running
this same fake page through ``main``'s ``owner_fulfillment.owner_to_ship``
(commit 95d5c295) and is pinned here literally. With the switch ON, Shopify
lines gain a separate ``shopify_label`` key and ``label`` keeps #1206's shape.
"""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import UUID

import pytest

from app import order_labels
from app import owner_fulfillment as dispatch

OWNER = UUID("11111111-1111-4111-8111-111111111111")
SHOPIFY_ITEM = UUID("22222222-2222-4222-8222-222222222222")
EBAY_ITEM = UUID("33333333-3333-4333-8333-333333333333")
# Far in the future so "post_overdue" never flips with the calendar.
PLACED = datetime(2099, 6, 1, 10, 0, tzinfo=timezone.utc)

PAGE = [
    {
        "order_item_id": SHOPIFY_ITEM, "order_number": "#1009", "source_reference": "8506160775515",
        "order_status": "PAID", "placed_at": PLACED, "source": "SHOPIFY", "ebay_order_id": None,
        "inventory_code": "INV-1", "physical_status": "SOLD", "card_name": "Uta", "game": "One Piece",
        "set_name": "OP06", "card_number": "001", "net_sale_minor": 1250,
        "shopify_order_id": "8506160775515", "shopify_line_item_id": "20106310025563",
        "shopify_variant_gid": "gid://shopify/ProductVariant/12345",
        "who_posts": "SELF", "posted_at": None, "tracking_number": None, "carrier": None,
        "delivered_at": None,
    },
    {
        "order_item_id": EBAY_ITEM, "order_number": "12-34567-89012", "source_reference": "12-34567-89012",
        "order_status": "PAID", "placed_at": PLACED, "source": "EBAY", "ebay_order_id": "12-34567-89012",
        "inventory_code": "INV-2", "physical_status": "SOLD", "card_name": "Luffy", "game": "One Piece",
        "set_name": "OP01", "card_number": "120", "net_sale_minor": 900,
        "shopify_order_id": None, "shopify_line_item_id": None, "shopify_variant_gid": None,
        "who_posts": "SELF", "posted_at": None, "tracking_number": None, "carrier": None,
        "delivered_at": None,
    },
]
EBAY_LABEL = {
    "id": UUID("44444444-4444-4444-8444-444444444444"), "order_item_id": EBAY_ITEM, "owner_id": OWNER,
    "uploaded_by_user_id": OWNER, "object_key": "labels/x.pdf", "content_type": "application/pdf",
    "size_bytes": 100, "sha256": "0" * 64, "tracking_number": "AB123456789GB", "carrier": "Royal Mail",
    "service": "ROYAL_MAIL_TRACKED_48", "source": "EBAY", "created_at": PLACED,
}


class FakeConnection:
    async def fetchval(self, statement, *params):
        if "to_regclass" in statement:
            return True
        return len(PAGE)

    async def fetch(self, statement, *params):
        if "order_item_tracking_events" in statement:
            return []
        if "tcg.order_item_labels" in statement:
            return [EBAY_LABEL]
        return [dict(row) for row in PAGE]


def run_to_ship(module, monkeypatch) -> dict:
    """The "to ship" response for ``PAGE`` from the given owner_fulfillment module."""

    @asynccontextmanager
    async def fake_connection(pool, user_id, request_id):
        yield FakeConnection()

    async def fake_access(connection):
        return {"owner_id": OWNER, "access_role": "OWNER"}

    monkeypatch.setattr(module, "user_connection", fake_connection)
    monkeypatch.setattr(module, "current_access_context", fake_access)
    monkeypatch.setattr(order_labels, "_labels_table_ready", False)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=object())),
                              state=SimpleNamespace(request_id="to-ship-coexistence"))
    return asyncio.run(module.owner_to_ship(request, SimpleNamespace(user_id=OWNER), 25, 0))


# Captured from main (95d5c295) with the fake page above; do not edit by hand.
# 24 Dec 2026: "inventory_id" added to each line on purpose (the seller's own item, for the
# Sell pictures). The fake rows above carry none, so it reads null. "to_post" (how many lines have no posting record) added the same day.
# Nothing else differs from that capture.
MAIN_RESPONSE = json.loads(r'''{"total": 2, "to_post": 2, "limit": 25, "offset": 0, "items": [{"order_item_id": "22222222-2222-4222-8222-222222222222", "order_number": "#1009", "placed_at": "2099-06-01T10:00:00+00:00", "order_status": "PAID", "inventory_id": null, "inventory_code": "INV-1", "card_name": "Uta", "game": "One Piece", "set_name": "OP06", "card_number": "001", "net_sale_minor": 1250, "state": "AWAITING_DISPATCH_SETUP", "blockers": ["PHYSICAL_SHIPPER_UNVERIFIED", "CARRIER_AND_SHOPIFY_FULFILMENT_NOT_CONNECTED"], "can_buy_label": false, "can_confirm_dispatched": false, "who_posts": "SELF", "post_by": "2099-06-03", "post_overdue": false, "postage_service": "ROYAL_MAIL_TRACKED", "postage_service_label": "Royal Mail Tracked", "posting": {"posted_at": null, "carrier": null, "tracking_number": null, "tracking_url": null, "delivered_at": null}, "can_mark_posted": true, "can_add_tracking": false, "channel": "SHOPIFY", "label": null, "delivery": {"stage": "NOT_POSTED", "label": "Waiting to be posted", "detail": null, "problem": false}, "carrier_status": null, "carrier_status_label": null, "estimated_delivery_at": null, "money": {"stage": "WAITING_DELIVERY", "label": "Held until 7 days after delivery", "available_on": null}, "timeline": []}, {"order_item_id": "33333333-3333-4333-8333-333333333333", "order_number": "12-34567-89012", "placed_at": "2099-06-01T10:00:00+00:00", "order_status": "PAID", "inventory_id": null, "inventory_code": "INV-2", "card_name": "Luffy", "game": "One Piece", "set_name": "OP01", "card_number": "120", "net_sale_minor": 900, "state": "AWAITING_DISPATCH_SETUP", "blockers": ["PHYSICAL_SHIPPER_UNVERIFIED", "CARRIER_AND_SHOPIFY_FULFILMENT_NOT_CONNECTED"], "can_buy_label": false, "can_confirm_dispatched": false, "who_posts": "SELF", "post_by": "2099-06-03", "post_overdue": false, "postage_service": "ROYAL_MAIL_TRACKED", "postage_service_label": "Royal Mail Tracked", "posting": {"posted_at": null, "carrier": null, "tracking_number": null, "tracking_url": null, "delivered_at": null}, "can_mark_posted": true, "can_add_tracking": false, "channel": "EBAY", "label": {"state": "READY", "text": "Label ready", "tracking_number": "AB123456789GB", "carrier": "Royal Mail", "service": "ROYAL_MAIL_TRACKED_48", "service_label": "Royal Mail Tracked 48", "content_type": "application/pdf", "attached_at": "2099-06-01T10:00:00+00:00", "service_warning": null, "can_print": true}, "delivery": {"stage": "NOT_POSTED", "label": "Waiting to be posted", "detail": null, "problem": false}, "carrier_status": null, "carrier_status_label": null, "estimated_delivery_at": null, "money": {"stage": "WAITING_DELIVERY", "label": "Held until 7 days after delivery", "available_on": null}, "timeline": []}], "capabilities": {"shopify_order_allocation": true, "carrier_label_purchase": false, "dispatch_confirmation": false, "shopify_tracking_sync": false, "buyer_address_access": false}, "note": "Dispatch remains on hold until shipper, genuine label and Shopify fulfillment checks are verified."}''')


def test_switch_off_to_ship_response_equals_main(monkeypatch):
    monkeypatch.delenv("TCG_SHOPIFY_LABELS_ENABLED", raising=False)

    async def must_not_run(*_args, **_kwargs):
        raise AssertionError("Shopify label states must not be read while the switch is off")

    monkeypatch.setattr(dispatch, "to_ship_label_states", must_not_run)
    response = run_to_ship(dispatch, monkeypatch)
    # Byte-for-byte: same keys, same order, same values as main.
    assert json.dumps(response) == json.dumps(MAIN_RESPONSE)
    shopify, ebay = response["items"]
    assert shopify["channel"] == "SHOPIFY" and shopify["label"] is None and "shopify_label" not in shopify
    assert ebay["channel"] == "EBAY" and ebay["label"]["state"] == "READY" and "shopify_label" not in ebay


def test_switch_on_shopify_lines_get_shopify_label_and_ebay_keeps_its_upload(monkeypatch):
    monkeypatch.setenv("TCG_SHOPIFY_LABELS_ENABLED", "true")
    asked: list = []
    bought = {"state": "PRINT", "can_get": False, "can_print": True, "tracking_number": "SH123456789GB"}

    async def fake_states(connection, access, order_item_ids):
        asked.append(list(order_item_ids))
        return {item_id: dict(bought) for item_id in order_item_ids}

    monkeypatch.setattr(dispatch, "to_ship_label_states", fake_states)
    response = run_to_ship(dispatch, monkeypatch)
    # Only the Shopify line is ever looked up for a Shopify-bought label.
    assert asked == [[SHOPIFY_ITEM]]
    shopify, ebay = response["items"]
    main_shopify, main_ebay = MAIN_RESPONSE["items"]
    assert shopify["shopify_label"] == bought
    # Everything main sends stays as it is; the Shopify label is one extra key.
    assert {k: v for k, v in shopify.items() if k != "shopify_label"} == main_shopify
    assert shopify["label"] is None
    assert ebay == main_ebay and "shopify_label" not in ebay


@pytest.mark.parametrize("enabled", ["false", "true"])
def test_ebay_line_is_never_given_a_shopify_label_even_if_states_claim_one(monkeypatch, enabled):
    monkeypatch.setenv("TCG_SHOPIFY_LABELS_ENABLED", enabled)

    async def greedy_states(connection, access, order_item_ids):
        return {SHOPIFY_ITEM: {"state": "GET_LABEL"}, EBAY_ITEM: {"state": "GET_LABEL"}}

    monkeypatch.setattr(dispatch, "to_ship_label_states", greedy_states)
    ebay = run_to_ship(dispatch, monkeypatch)["items"][1]
    assert "shopify_label" not in ebay and ebay["label"]["state"] == "READY"
