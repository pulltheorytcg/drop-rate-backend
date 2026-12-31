"""Disposable PostgreSQL proof that a sale on one channel updates the other.

Drives the real webhook routes (``POST /api/v1/ebay/order-notifications`` and
``POST /api/v1/shopify/webhooks``) end to end on production's order-path
schema plus the eBay migrations: real order recording, stock guards, money
triggers and channel-state functions. Only the two remote APIs are fakes (an
in-memory eBay and an in-memory Shopify); nothing leaves this machine.

1. an eBay sale sets the Shopify quantity to zero and marks the card SOLD;
2. a replayed eBay notification does nothing twice;
3. Shopify failing after an eBay sale: refused answer (eBay re-sends), founder
   alert, and the re-send finishes the job and closes the alert;
4. a Shopify sale ends the eBay listing; a replay does nothing twice;
5. eBay failing after a Shopify sale: refused answer (Shopify re-sends),
   listing flagged, founder alert, and the re-send finishes the job;
6. a cancelled Shopify order puts the eBay listing back
   (FAILED on main for every fee-priced listing; fixed by migration
   20261202120000 plus the price check in restore_ebay_after_shopify_release);
7. the same card bought on both channels: one sale, the other refused loudly;
8. an eBay order that also holds items listed on eBay by hand: Drop Rate's card
   is recorded and leaves Shopify, the founder is told about the rest. A multi-buy
   discount is taken off what is recorded.

Run in CI by .github/workflows/ebay-channel.yml.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
from types import SimpleNamespace
from uuid import uuid4

import httpx
from fastapi import FastAPI

from app import channel_alerts, ebay_fees, ebay_refunds, ebay_sales, shopify, shopify_pipeline, whatnot_sales
from app.ebay_sell_client import EbaySellApiError
from app.shopify_client import ShopifyApiError

from ebay_channel_schema import SHOP, World, apply_restore_migration, connect

SECRET = "test-shopify-secret"


class FakeEbay:
    """An eBay seller account: offers that are published or not, and orders."""

    def __init__(self):
        self.live: dict[str, str | None] = {}  # offer id -> listing id when published
        self.listing: dict[str, str] = {}
        self.orders: dict[str, dict] = {}
        self.calls: list[tuple] = []
        self.fail_withdraw = 0

    def add(self, card):
        self.live[card["offer"]] = card["listing"]
        self.listing[card["offer"]] = card["listing"]

    async def get_public_key(self, kid):
        return {}

    async def get_order(self, order_id):
        self.calls.append(("get_order", order_id))
        return self.orders[order_id]

    async def get_offer(self, offer_id):
        listing = self.live.get(offer_id)
        return {"offerId": offer_id, "status": "PUBLISHED" if listing else "UNPUBLISHED",
                **({"listing": {"listingId": listing}} if listing else {})}

    async def withdraw_offer(self, offer_id):
        self.calls.append(("withdraw", offer_id))
        if self.fail_withdraw:
            self.fail_withdraw -= 1
            raise EbaySellApiError("eBay is down", retryable=True)
        self.live[offer_id] = None

    async def publish_offer(self, offer_id):
        self.calls.append(("publish", offer_id))
        self.live[offer_id] = self.listing[offer_id]
        return self.listing[offer_id]

    def count(self, kind, offer_id=None):
        return sum(1 for call in self.calls if call[0] == kind and (offer_id is None or call[1] == offer_id))


class FakeShopify:
    """A Shopify store: a quantity per inventory item and a status per product."""

    def __init__(self):
        self.quantity: dict[str, int] = {}
        self.status: dict[str, str] = {}
        self.variant: dict[str, tuple[str, str]] = {}
        self.calls: list[tuple] = []
        self.fail = 0

    def add(self, card):
        link = card["shopify"]
        self.quantity[link["inventory_item"]] = 1
        self.status[link["product"]] = "ACTIVE"
        self.variant[link["product"]] = (link["variant"], link["inventory_item"])

    async def set_inventory_quantity(self, *, inventory_item_id, location_id, quantity, idempotency_key):
        self.calls.append(("quantity", inventory_item_id, quantity, idempotency_key))
        if self.fail:
            self.fail -= 1
            raise ShopifyApiError("Shopify is down")
        self.quantity[inventory_item_id] = quantity

    async def set_product_status(self, *, product_id, status):
        self.calls.append(("status", product_id, status))
        self.status[product_id] = status

    async def get_product_snapshot(self, product_id):
        variant, inventory_item = self.variant[product_id]
        return {"status": self.status[product_id],
                "variants": {"nodes": [{"id": variant, "inventoryQuantity": self.quantity[inventory_item]}]}}


async def main():
    db, pool = await connect()
    try:
        world = World(db)
        await world.seed_accounts()
        admin, seller, founder = world.admin, world.seller, world.founder
        settings = SimpleNamespace(
            ebay_shared_store_owner_id=str(founder), ebay_marketplace_id="EBAY_GB",
            ebay_client_id="client", ebay_client_secret="secret",
            ebay_notification_endpoint="https://drop-rate.test.invalid/api/v1/ebay/order-notifications",
            ebay_notification_verification_token="drop_rate_order_notifications_1234567890",
            ebay_price_markup_bps=0, ebay_fee_cover_enabled=True, ebay_fee_variable_bps=1125,
            ebay_per_order_fee_minor=30, ebay_per_order_fee_large_minor=40,
            ebay_per_order_fee_threshold_minor=1000, ebay_listing_fee_minor=30,
            ebay_standard_shipping_minor=290, ebay_fee_recording_enabled=False,
            shopify_client_secret=SECRET, shopify_shop_domain=SHOP,
            catalogue_maintenance_actor_user_id=str(admin),
        )
        # whatnot_sales: the Whatnot switches are absent here, i.e. off (the default),
        # so every scenario below also proves the Whatnot hooks then do nothing.
        for module in (ebay_sales, ebay_fees, ebay_refunds, shopify, shopify_pipeline, channel_alerts,
                       whatnot_sales):
            module.get_settings = lambda: settings
        ebay, store = FakeEbay(), FakeShopify()

        async def fake_seller_client(pool_, settings_, *, owner_id=None):
            return ebay, None

        ebay_sales.seller_client = fake_seller_client
        ebay_sales._shopify_client = lambda settings_: store
        ebay_sales._decode_signature_header = lambda value: ("kid", b"")
        ebay_sales.verify_ebay_notification_signature = lambda payload, header, key: True

        app = FastAPI()
        app.include_router(ebay_sales.router)
        app.include_router(shopify.router)
        app.state.db_pool = pool
        http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test.invalid")

        async def card(owner=None, *, store_price=137, ebay_price=259, **kwargs):
            made = await world.card(owner or seller, store_price=store_price, ebay_price=ebay_price, **kwargs)
            ebay.add(made)
            if made["shopify"]:
                store.add(made)
            return made

        async def ebay_notify(order_id, cards, notification_id=None, by_hand=()):
            ebay.orders[order_id] = world.ebay_order(order_id, cards, by_hand=by_hand)
            body = {"metadata": {"topic": "ORDER_CONFIRMATION"},
                    "notification": {"notificationId": notification_id or f"n-{order_id}",
                                     "data": {"order": {"orderId": order_id}}}}
            return await http.post("/api/v1/ebay/order-notifications", json=body,
                                   headers={"X-EBAY-SIGNATURE": "signed"})

        def shopify_order(made, number):
            return {
                "id": 9_000_000_000 + number, "name": f"#DR{number}", "currency": "GBP",
                "created_at": "2026-12-01T10:00:00Z", "processed_at": "2026-12-01T10:00:05Z",
                "line_items": [{"id": 5_000_000 + number, "variant_id": made["shopify"]["variant_id"],
                                "product_id": made["shopify"]["product_id"], "quantity": 1,
                                "price": f"{made['store_price'] / 100:.2f}", "total_discount": "0.00"}],
                "shipping_address": {"country_code": "GB"},
                "shipping_lines": [{"title": "Royal Mail Tracked 48", "price": "2.90", "discounted_price": "2.90"}],
            }

        async def shopify_hook(topic, payload, webhook_id):
            raw = json.dumps(payload).encode()
            signature = base64.b64encode(hmac.new(SECRET.encode(), raw, hashlib.sha256).digest()).decode()
            return await http.post("/api/v1/shopify/webhooks", content=raw, headers={
                "X-Shopify-Hmac-Sha256": signature, "X-Shopify-Webhook-Id": webhook_id,
                "X-Shopify-Topic": topic, "X-Shopify-Shop-Domain": SHOP, "Content-Type": "application/json"})

        async def state(made):
            row = await db.fetchrow(
                """select i.status, e.state as ebay, e.withdrawal_reason, e.last_error_code,
                          s.sync_state as shopify,
                          (select count(*) from tcg.order_items oi where oi.inventory_id=i.id) as sales,
                          (select count(*) from tcg.financial_ledger_entries le join tcg.order_items oi
                             on oi.id=le.order_item_id where oi.inventory_id=i.id) as ledger_rows
                   from tcg.inventory_items i
                   join tcg.ebay_inventory_links e on e.inventory_id=i.id
                   left join tcg.shopify_inventory_links s on s.inventory_id=i.id
                   where i.id=$1""", made["item"])
            return dict(row)

        async def alerts(code, status="OPEN"):
            return await db.fetchval(
                "select count(*) from tcg.action_required_items where code=$1 and status=$2", code, status)

        async def ebay_event(notification_id):
            return await db.fetchval("select status from tcg.ebay_webhook_events where notification_id=$1",
                                     notification_id)

        async def shopify_event(webhook_id):
            return await db.fetchval("select status from tcg.shopify_webhook_events where webhook_id=$1",
                                     webhook_id)

        # 1. An eBay sale sets Shopify to zero and marks the card SOLD.
        one = await card()
        response = await ebay_notify("11-001", [one])
        assert response.status_code == 204, response.text
        assert store.quantity[one["shopify"]["inventory_item"]] == 0
        assert store.status[one["shopify"]["product"]] == "DRAFT"
        after = await state(one)
        assert (after["status"], after["ebay"], after["shopify"], after["sales"]) == ("SOLD", "SOLD", "SOLD", 1)
        assert await db.fetchval("select source from tcg.orders where source_reference='11-001'") == "EBAY"
        assert await ebay_event("n-11-001") == "PROCESSED"
        print("1 eBay sale: Shopify quantity 0, product off sale, card SOLD, order recorded as EBAY")

        # 2. Replays do nothing twice: the same notification, and eBay telling us again under a new id.
        shopify_calls, order_reads = len(store.calls), ebay.count("get_order")
        assert (await ebay_notify("11-001", [one])).status_code == 204
        assert len(store.calls) == shopify_calls and ebay.count("get_order") == order_reads
        assert (await ebay_notify("11-001", [one], notification_id="n-11-001-again")).status_code == 204
        assert await state(one) == after, "a replay changed the sale"
        assert await db.fetchval("select count(*) from tcg.orders where source_reference='11-001'") == 1
        assert store.quantity[one["shopify"]["inventory_item"]] == 0
        keys = {call[3] for call in store.calls if call[0] == "quantity"}
        assert len(keys) == 1, "the repeat used a different Shopify idempotency key"
        print("2 replayed eBay notification: no second order, no second ledger row, same Shopify write key")

        # 3. Shopify is down right after an eBay sale.
        two = await card()
        store.fail = 1
        response = await ebay_notify("11-002", [two])
        assert response.status_code in {409, 502}, response.status_code
        assert await ebay_event("n-11-002") == "FAILED"
        failed = await state(two)
        assert (failed["status"], failed["ebay"], failed["shopify"], failed["sales"]) == ("SOLD", "SOLD", "SOLD", 1)
        assert store.quantity[two["shopify"]["inventory_item"]] == 1, "fake should still show stock"
        assert await alerts("EBAY_SALE_SHOPIFY_NOT_UPDATED") == 1
        response = await ebay_notify("11-002", [two])  # eBay sends it again
        assert response.status_code == 204
        assert store.quantity[two["shopify"]["inventory_item"]] == 0
        assert await ebay_event("n-11-002") == "PROCESSED"
        assert (await state(two))["sales"] == 1 and (await state(two))["ledger_rows"] == failed["ledger_rows"]
        assert await alerts("EBAY_SALE_SHOPIFY_NOT_UPDATED") == 0
        assert await alerts("EBAY_SALE_SHOPIFY_NOT_UPDATED", "RESOLVED") == 1
        print("3 Shopify down after an eBay sale: refused, founder alerted, re-send zeroes Shopify, alert closed")

        # 4. A Shopify sale ends the eBay listing.
        three = await card()
        response = await shopify_hook("orders/paid", shopify_order(three, 3), "wh-3-paid")
        assert response.status_code == 200 and response.json()["action"] == "PAID_ORDER_RECORDED", response.text
        assert ebay.live[three["offer"]] is None
        after = await state(three)
        assert (after["status"], after["ebay"], after["withdrawal_reason"], after["sales"]) == (
            "SOLD", "WITHDRAWN", "SHOPIFY_SOLD", 1)
        assert await db.fetchval("select source from tcg.orders where source_reference=$1",
                                 str(9_000_000_003)) == "SHOPIFY"
        withdrawals = ebay.count("withdraw", three["offer"])
        replay = await shopify_hook("orders/paid", shopify_order(three, 3), "wh-3-paid")
        assert replay.status_code == 200 and replay.json()["duplicate"] is True
        again = await shopify_hook("orders/paid", shopify_order(three, 3), "wh-3-paid-new-id")
        assert again.status_code == 200 and again.json()["action"] == "ORDER_ALREADY_RECORDED", again.text
        assert ebay.count("withdraw", three["offer"]) == withdrawals and await state(three) == after
        print("4 Shopify sale: eBay offer withdrawn (SHOPIFY_SOLD), card SOLD; replays do nothing twice")

        # 5. eBay is down right after a Shopify sale.
        four = await card()
        ebay.fail_withdraw = 1
        response = await shopify_hook("orders/paid", shopify_order(four, 4), "wh-4-paid")
        assert response.status_code == 502 and response.json()["error_code"] == "CROSS_CHANNEL_EBAY_ERROR"
        assert await shopify_event("wh-4-paid") == "FAILED"
        failed = await state(four)
        assert (failed["status"], failed["ebay"], failed["sales"]) == ("SOLD", "ERROR", 1)
        assert failed["last_error_code"] == "CROSS_CHANNEL:SHOPIFY_SOLD"
        assert ebay.live[four["offer"]] is not None, "fake should still show the listing"
        assert await alerts("SHOPIFY_SALE_EBAY_NOT_UPDATED") == 1
        response = await shopify_hook("orders/paid", shopify_order(four, 4), "wh-4-paid")  # Shopify re-sends
        assert response.status_code == 200, response.text
        assert ebay.live[four["offer"]] is None
        fixed = await state(four)
        assert (fixed["ebay"], fixed["withdrawal_reason"], fixed["sales"], fixed["ledger_rows"]) == (
            "WITHDRAWN", "SHOPIFY_SOLD", 1, failed["ledger_rows"])
        assert await shopify_event("wh-4-paid") == "PROCESSED"
        assert await alerts("SHOPIFY_SALE_EBAY_NOT_UPDATED") == 0
        print("5 eBay down after a Shopify sale: refused, listing flagged, founder alerted, re-send ends the listing")

        # 6. A cancelled Shopify order puts the eBay listing back.
        five = await card()
        response = await shopify_hook("orders/create", shopify_order(five, 5), "wh-5-create")
        assert response.status_code == 200 and response.json()["action"] == "PENDING_ORDER_RESERVED", response.text
        held = await state(five)
        assert (held["status"], held["ebay"], held["withdrawal_reason"]) == ("RESERVED", "WITHDRAWN", "SHOPIFY_RESERVED")
        assert ebay.live[five["offer"]] is None
        response = await shopify_hook("orders/cancelled", shopify_order(five, 5), "wh-5-cancel")
        assert response.status_code == 200 and response.json()["action"] == "PENDING_ORDER_RELEASED", response.text
        on_main = await state(five)
        # With main's database function the fee-covering eBay price (2.59 for a
        # 1.37 card) never equals store price x markup, so nothing is restored.
        # Before this branch that was silent; now the link says so.
        assert on_main["status"] == "APPROVED" and ebay.live[five["offer"]] is None
        assert (on_main["ebay"], on_main["last_error_code"]) == ("ERROR", "RESTORE_NOT_READY"), on_main
        print("6a main's restore check: cancelled Shopify order did NOT relist a fee-priced card (now flagged)")

        await apply_restore_migration(db)
        six = await card()
        assert (await shopify_hook("orders/create", shopify_order(six, 6), "wh-6-create")).status_code == 200
        assert ebay.live[six["offer"]] is None
        assert (await shopify_hook("orders/cancelled", shopify_order(six, 6), "wh-6-cancel")).status_code == 200
        back = await state(six)
        assert (back["status"], back["ebay"], back["withdrawal_reason"], back["shopify"], back["sales"]) == (
            "APPROVED", "LIVE", None, "PUBLISHED", 0), back
        assert ebay.live[six["offer"]] == six["listing"] and ebay.count("publish", six["offer"]) == 1
        replay = await shopify_hook("orders/cancelled", shopify_order(six, 6), "wh-6-cancel-new-id")
        assert replay.status_code == 200 and ebay.count("publish", six["offer"]) == 1
        # ...and it can still be sold on eBay afterwards.
        assert (await ebay_notify("11-006", [six])).status_code == 204
        assert (await state(six))["status"] == "SOLD"

        seven = await card()
        assert (await shopify_hook("orders/create", shopify_order(seven, 7), "wh-7-create")).status_code == 200
        # The price eBay last showed no longer matches what the store price needs
        # (a reserved card cannot be edited, so the listing side is moved here).
        await db.execute("update tcg.ebay_inventory_links set listed_price_minor=219 where inventory_id=$1",
                         seven["item"])
        assert (await shopify_hook("orders/cancelled", shopify_order(seven, 7), "wh-7-cancel")).status_code == 200
        changed = await state(seven)
        assert (changed["ebay"], changed["last_error_code"]) == ("ERROR", "RESTORE_PRICE_CHANGED"), changed
        assert ebay.live[seven["offer"]] is None, "a stale price was republished"
        print("6b with migration 20261202120000: listing back LIVE once; a changed price is flagged, not relisted")

        # 7. The same card bought on both channels.
        eight = await card()
        assert (await shopify_hook("orders/paid", shopify_order(eight, 8), "wh-8-paid")).status_code == 200
        ebay.live[eight["offer"]] = eight["listing"]  # the eBay buyer got in before the withdrawal landed
        response = await ebay_notify("11-008", [eight])
        assert response.status_code == 409, response.status_code
        lost = await state(eight)
        assert lost["sales"] == 1 and lost["status"] == "SOLD"
        assert await db.fetchval("select count(*) from tcg.orders where source_reference='11-008'") == 0
        assert await ebay_event("n-11-008") == "FAILED" and await alerts("EBAY_ORDER_CONFLICT") == 1
        assert (await ebay_notify("11-008", [eight])).status_code == 409 and await alerts("EBAY_ORDER_CONFLICT") == 1

        nine = await card()
        assert (await ebay_notify("11-009", [nine])).status_code == 204
        response = await shopify_hook("orders/paid", shopify_order(nine, 9), "wh-9-paid")
        assert response.status_code == 500, response.text
        assert (await state(nine))["sales"] == 1
        assert await db.fetchval("select count(*) from tcg.orders where source='SHOPIFY' and source_reference=$1",
                                 str(9_000_000_009)) == 0
        assert await alerts("SHOPIFY_ORDER_NOT_RECORDED") >= 1

        ten = await card()
        ebay_order = world.ebay_order("11-010", [ten])

        async def shopify_paid():
            async with pool.acquire() as connection:
                try:
                    async with connection.transaction():
                        await shopify_pipeline.process_shopify_webhook(
                            connection, topic="orders/paid", payload=shopify_order(ten, 10), webhook_id="wh-10")
                    return "SHOPIFY"
                except shopify_pipeline.ShopifyProcessingError:
                    return None

        async def ebay_paid():
            try:
                await ebay_sales._record_ebay_order(pool, ebay_order)
                return "EBAY"
            except ebay_sales.EbayChannelConflict:
                return None

        winners = [w for w in await asyncio.gather(shopify_paid(), ebay_paid()) if w]
        both = await state(ten)
        assert len(winners) == 1 and both["sales"] == 1 and both["status"] == "SOLD", (winners, both)
        assert await db.fetchval(
            "select count(*) from tcg.financial_ledger_entries le join tcg.order_items oi on oi.id=le.order_item_id "
            "where oi.inventory_id=$1 and le.entry_type='SALE_REVENUE'", ten["item"]) == 1
        print(f"7 same card on both channels: one sale ({winners[0]} won the race), the other refused and alerted")

        # 8. One eBay order: a Drop Rate card and two of something listed on eBay by hand.
        async def told(order_id, status="OPEN"):
            row = await db.fetchrow(
                "select detail,metadata from tcg.action_required_items where code='EBAY_UNMANAGED_ORDER_LINES' "
                "and status=$2 and metadata->>'order_reference'=$1", order_id, status)
            return dict(row) if row else None

        mixed = await card(store_price=500, ebay_price=600)
        response = await ebay_notify("11-020", [mixed], by_hand=[("hand-1", 1200, 2)])
        assert response.status_code == 204, response.text
        sold = await state(mixed)
        assert (sold["status"], sold["ebay"], sold["shopify"], sold["sales"]) == ("SOLD", "SOLD", "SOLD", 1), sold
        assert store.quantity[mixed["shopify"]["inventory_item"]] == 0
        assert store.status[mixed["shopify"]["product"]] == "DRAFT"
        assert await ebay_event("n-11-020") == "PROCESSED"
        # Postage of 2.90 shared by price over the whole order: a third is this card's.
        assert await world.ledger_totals(mixed["item"]) == {
            "SALE_REVENUE": 600, "SHIPPING_REVENUE": 97, "COMMISSION": -60}
        alert = await told("11-020")
        assert "2 x Item hand-1 (SKU DR-hand-1)" in alert["detail"], alert
        assert alert["metadata"]["whole_order"] is False and len(alert["metadata"]["lines"]) == 1
        assert await db.fetchval("select count(*) from tcg.order_items oi join tcg.orders o on o.id=oi.order_id "
                                 "where o.source_reference='11-020'") == 1
        # eBay telling us again under a new id changes nothing.
        assert (await ebay_notify("11-020", [mixed], notification_id="n-11-020-again",
                                  by_hand=[("hand-1", 1200, 2)])).status_code == 204
        assert await state(mixed) == sold

        # A 20% multi-buy: the ledger holds what the buyer paid, not the listed price.
        bargain = await card(store_price=500, ebay_price=600)
        ebay.orders["11-024"] = world.ebay_order("11-024", [bargain])
        ebay.orders["11-024"]["lineItems"][0]["discountedLineItemCost"] = {"value": "4.80", "currency": "GBP"}
        response = await http.post("/api/v1/ebay/order-notifications", headers={"X-EBAY-SIGNATURE": "signed"}, json={
            "metadata": {"topic": "ORDER_CONFIRMATION"},
            "notification": {"notificationId": "n-11-024", "data": {"order": {"orderId": "11-024"}}}})
        assert response.status_code == 204, response.text
        assert await world.ledger_totals(bargain["item"]) == {
            "SALE_REVENUE": 480, "SHIPPING_REVENUE": 290, "COMMISSION": -48}

        # Nothing of Drop Rate's on the order: accepted, no sale recorded, founder told.
        orders_before = await db.fetchval("select count(*) from tcg.orders")
        response = await ebay_notify("11-021", [], by_hand=[("hand-2", 900, 1)])
        assert response.status_code == 204, response.text
        assert await db.fetchval("select count(*) from tcg.orders") == orders_before
        assert (await told("11-021"))["metadata"]["whole_order"] is True
        assert await ebay_event("n-11-021") == "PROCESSED"

        # A double sale is still refused loudly when the order also has a by-hand item.
        response = await ebay_notify("11-022", [mixed], by_hand=[("hand-3", 900, 1)])
        assert response.status_code == 409 and await ebay_event("n-11-022") == "FAILED"
        assert (await state(mixed))["sales"] == 1

        # A Drop Rate SKU under a listing number we do not hold is refused and alerted, not waved through.
        unknown = await card()
        ebay.orders["11-023"] = world.ebay_order("11-023", [unknown])
        ebay.orders["11-023"]["lineItems"][0].update(legacyItemId="listing-not-saved", sku=f"INV-EC-{unknown['tag']}")
        response = await http.post("/api/v1/ebay/order-notifications", headers={"X-EBAY-SIGNATURE": "signed"}, json={
            "metadata": {"topic": "ORDER_CONFIRMATION"},
            "notification": {"notificationId": "n-11-023", "data": {"order": {"orderId": "11-023"}}}})
        assert response.status_code == 502, response.text
        assert await ebay_event("n-11-023") == "FAILED" and await alerts("EBAY_ORDER_NOT_RECORDED") == 1
        assert (await state(unknown))["sales"] == 0 and await told("11-023") is None
        print("8 mixed eBay order: Drop Rate's card sold and off Shopify, by-hand items reported; wholly by-hand "
              "order accepted; double sale and unknown listing number still refused")

        await http.aclose()
        print("Cross-channel sync PostgreSQL: eBay->Shopify, Shopify->eBay, cancel restore, failures, "
              "replays, double sale passed")
    finally:
        await pool.close()
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
