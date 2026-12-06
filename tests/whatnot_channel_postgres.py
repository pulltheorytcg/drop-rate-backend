"""Disposable PostgreSQL proof of the Whatnot channel, end to end, with no network.

Runs the real ``whatnot_sales`` / ``whatnot_fees`` modules and the real
``WhatnotClient`` on production's order-path schema plus the eBay migrations
and ``20261204120000_whatnot_channel_v1.sql`` (tests/ebay_channel_schema.py), with the real stock guards,
commission, immutability and audit triggers. Whatnot is an in-memory fake
behind an ``httpx.MockTransport`` (tests/whatnot_fake.py) that only knows the
documented operations; eBay and Shopify are the in-memory fakes of the
cross-channel test. The one stand-in inside Drop Rate is the stock image lookup
(the fixture's media table is a slim copy; the stock-only rule itself is
covered in tests/test_whatnot_channel.py).

 A  switches off: no outbound call at all (publish, withdraw, webhook, fees)
 B  happy path publish, read back and verified
 C  duplicate publish; and a retry after a lost answer never makes a second product
 D  stale version; and the card changing while Whatnot was publishing
 E  wrong owner
 F  Whatnot 429 and 5xx; a half-finished publish is taken down again (rollback)
 G  a Whatnot sale takes the card off Shopify and eBay; owner, commission, ledger
 H  duplicate webhook; the same order again under a new webhook id
 I  bad, missing and stale signatures; another seller's webhook
 J  a sale on Shopify or eBay takes the card off Whatnot; Whatnot down -> retried
 K  a held Shopify order hides the Whatnot listing and a cancellation puts it back
 L  late Whatnot order for a card sold elsewhere: never sold twice, founder alerted
 M  invalid provider data: two of a card, not pounds, a product Drop Rate does not manage
 N  partial failure: Shopify down after a Whatnot sale -> alert, reconciliation finishes
 O  pending orders wait; the poll records an order whose webhook never came
 P  fees from Whatnot's financial report, once; bad rows are left for a person
 Q  the seller's money: posted, delivered, released as sale - commission - fee
 R  Whatnot cancels a recorded sale: release is held until a person records it
 S  the owner taking the card off sale takes it off Whatnot

Run in CI by .github/workflows/whatnot-channel.yml.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
from fastapi import FastAPI, HTTPException

from app import (channel_alerts, ebay_fees, ebay_refunds, ebay_sales, funds_release, order_posting,
                 sale_reconciliation, shopify, shopify_pipeline, whatnot_fees, whatnot_sales)
from app.whatnot_client import WhatnotClient

from cross_channel_sync_postgres import FakeEbay, FakeShopify
from ebay_channel_schema import SHOP, World, apply_restore_migration, connect
from whatnot_fake import SELLER_ID, TOKEN, WEBHOOK_SECRET, FakeWhatnot

SECRET = "test-shopify-secret"
STOCK_IMAGE = "https://cdn.shopify.com/s/files/1/0000/0001/files/stock-card.jpg"


async def _no_sleep(_seconds: float) -> None:
    return None


async def main():
    db, pool = await connect()
    try:
        await apply_restore_migration(db)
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
            whatnot_api_token=TOKEN, whatnot_webhook_secret=WEBHOOK_SECRET, whatnot_seller_id=SELLER_ID,
            whatnot_dimension_profile_id="77", whatnot_publish_enabled=False,
            whatnot_seller_sync_enabled=False, whatnot_fee_recording_enabled=False,
            whatnot_price_markup_bps=0,
        )
        for module in (ebay_sales, ebay_fees, ebay_refunds, shopify, shopify_pipeline, channel_alerts,
                       whatnot_sales, whatnot_fees):
            module.get_settings = lambda: settings
        ebay, store, whatnot = FakeEbay(), FakeShopify(), FakeWhatnot()
        client = WhatnotClient(api_token=TOKEN, transport=whatnot.transport, sleep=_no_sleep,
                               min_interval_seconds=0)
        whatnot_sales._client = lambda settings_: client
        whatnot_fees.whatnot_client = lambda settings_: client

        async def stock_image(connection, item):
            return {"blockers": [], "imageUrls": [STOCK_IMAGE]}

        whatnot_sales._stock_image = stock_image

        async def shopify_fees_not_settled(**kwargs):
            # The Shopify sales made in this test have no Shopify to read fees from.
            return {"fees_complete": False}

        sale_reconciliation._reconcile_shopify_fees_once = shopify_fees_not_settled

        async def fake_seller_client(pool_, settings_, *, owner_id=None):
            return ebay, None

        ebay_sales.seller_client = fake_seller_client
        ebay_sales._shopify_client = lambda settings_: store
        ebay_sales._decode_signature_header = lambda value: ("kid", b"")
        ebay_sales.verify_ebay_notification_signature = lambda payload, header, key: True

        app = FastAPI()
        for router in (ebay_sales.router, shopify.router, whatnot_sales.router):
            app.include_router(router)
        app.state.db_pool = pool
        http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test.invalid")

        def switches(on: bool, *, fees: bool | None = None):
            settings.whatnot_publish_enabled = settings.whatnot_seller_sync_enabled = on
            settings.whatnot_fee_recording_enabled = on if fees is None else fees

        async def card(owner=None, *, store_price=1500, ebay_price=1799, **kwargs):
            made = await world.card(owner or seller, store_price=store_price, ebay_price=ebay_price, **kwargs)
            made["sku"] = f"INV-EC-{made['tag']}"
            ebay.add(made)
            if made["shopify"]:
                store.add(made)
            return made

        async def version(made):
            return await db.fetchval("select version from tcg.inventory_items where id=$1", made["item"])

        async def publish(made, *, user=None, at_version=None):
            return await whatnot_sales.publish_inventory_to_whatnot(
                pool, inventory_id=made["item"], expected_version=at_version or await version(made),
                user_id=user or world.seller_user, request_id=f"test:{uuid4()}")

        async def listed(owner=None, **kwargs):
            made = await card(owner, **kwargs)
            user = world.seller_user if (owner or seller) == seller else admin
            result = await publish(made, user=user)
            assert result["status"] == "LIVE", result
            made["product"] = result["whatnot_product_id"]
            return made

        async def refused(coroutine, status):
            try:
                await coroutine
            except HTTPException as exc:
                assert exc.status_code == status, (exc.status_code, exc.detail)
                return exc.detail
            raise AssertionError(f"expected HTTP {status}")

        async def link(made):
            row = await db.fetchrow("select * from tcg.whatnot_inventory_links where inventory_id=$1", made["item"])
            return dict(row) if row else None

        async def state(made):
            return dict(await db.fetchrow(
                """select i.status, w.state as whatnot, w.withdrawal_reason as whatnot_reason,
                          w.last_error_code as whatnot_error, e.state as ebay, e.withdrawal_reason as ebay_reason,
                          s.sync_state as shopify,
                          (select count(*) from tcg.order_items oi where oi.inventory_id=i.id) as sales
                   from tcg.inventory_items i
                   left join tcg.whatnot_inventory_links w on w.inventory_id=i.id
                   left join tcg.ebay_inventory_links e on e.inventory_id=i.id
                   left join tcg.shopify_inventory_links s on s.inventory_id=i.id
                   where i.id=$1""", made["item"]))

        async def alerts(code, reference=None, status="OPEN"):
            return await db.fetchval(
                "select count(*) from tcg.action_required_items where code=$1 and status=$2 "
                "and ($3::text is null or metadata->>'order_reference'=$3)", code, status, reference)

        async def event(webhook_id):
            return await db.fetchval("select status from tcg.whatnot_webhook_events where webhook_id=$1", webhook_id)

        async def hook(order_id, **kwargs):
            body, headers = whatnot.webhook(order_id, **kwargs)
            response = await http.post("/api/v1/whatnot/webhooks", content=body, headers=headers)
            await whatnot_sales.drain_background()
            return response, headers["webhook-id"]

        async def ledger(made):
            totals: dict[str, int] = {}
            for row in await world.ledger(made["item"]):
                totals[row["entry_type"]] = totals.get(row["entry_type"], 0) + row["amount_minor"]
            return totals

        def shopify_order(made, number):
            return {
                "id": 9_100_000_000 + number, "name": f"#WN{number}", "currency": "GBP",
                "created_at": "2026-12-01T10:00:00Z", "processed_at": "2026-12-01T10:00:05Z",
                "line_items": [{"id": 5_100_000 + number, "variant_id": made["shopify"]["variant_id"],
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

        async def ebay_notify(order_id, cards):
            ebay.orders[order_id] = world.ebay_order(order_id, cards)
            body = {"metadata": {"topic": "ORDER_CONFIRMATION"},
                    "notification": {"notificationId": f"n-{order_id}", "data": {"order": {"orderId": order_id}}}}
            return await http.post("/api/v1/ebay/order-notifications", json=body,
                                   headers={"X-EBAY-SIGNATURE": "signed"})

        # A. Everything off (the default): nothing leaves this process.
        first = await card()
        orders_before = await db.fetchval("select count(*) from tcg.orders where source='WHATNOT'")
        detail = await refused(publish(first), 409)
        assert set(detail["missing"]) == {"TCG_WHATNOT_SELLER_SYNC_ENABLED", "TCG_WHATNOT_PUBLISH_ENABLED"}
        settings.whatnot_seller_sync_enabled = True          # sync on, publishing still off
        assert (await refused(publish(first), 409))["missing"] == ["TCG_WHATNOT_PUBLISH_ENABLED"]
        settings.whatnot_seller_sync_enabled = False
        await whatnot_sales.withdraw_whatnot_for_inventory(pool, [str(first["item"])], reason="NOT_FOR_SALE")
        await whatnot_sales.sync_whatnot_after_shopify_result(
            pool, {"action": "PAID_ORDER_RECORDED", "items": [{"inventory_id": str(first["item"])}]})
        assert await whatnot_sales.reconcile_whatnot_orders(pool) == {
            "events_retried": 0, "orders_seen": 0, "orders_processed": 0, "failed": 0}
        assert await whatnot_fees.run_whatnot_fee_pass(pool, admin) == {}
        off_order = whatnot.buy("999")                      # a signed order webhook while sync is off
        response, off_id = await hook(off_order)
        assert response.status_code == 204 and await event(off_id) == "RECEIVED"
        assert whatnot.calls == [] and await link(first) is None
        assert await db.fetchval("select count(*) from tcg.orders where source='WHATNOT'") == orders_before
        await db.execute("update tcg.whatnot_webhook_events set status='IGNORED' where webhook_id=$1", off_id)
        print("A switches off: publish refused, withdraw/sync/reconcile/fees/webhook made no outbound call")

        # B. Happy path.
        switches(True)
        result = await publish(first)
        product = result["whatnot_product_id"]
        assert result["status"] == "LIVE" and result["idempotent"] is False
        remote, variant = whatnot.products[product], whatnot.variants[product]
        assert remote["external_id"] == first["sku"] and variant["sku"] == first["sku"]
        assert variant["price"] == {"amount": "15.00", "currency": "GBP"} and whatnot.quantity(product) == 1
        assert whatnot.on_sale(product) and remote["media"] == [{"url": STOCK_IMAGE}]
        assert remote["category"] == {"id": "2"} and remote["dimension_profile"] == {"id": "77"}
        saved = await link(first)
        assert (saved["state"], saved["sku"], saved["owner_id"], saved["listed_price_minor"],
                saved["last_synced_quantity"]) == ("LIVE", first["sku"], seller, 1500, 1)
        assert saved["whatnot_variant_id"] == variant["id"] and saved["published_at"] is not None
        assert whatnot.tokens_seen == {f"Bearer {TOKEN}"}
        print("B publish: one product, exact SKU, 15.00 GBP, quantity 1, stock image only, read back, LIVE")

        # C. Duplicate publish does nothing twice.
        calls = len(whatnot.calls)
        again = await publish(first)
        assert again["idempotent"] is True and len(whatnot.calls) == calls and len(whatnot.products) == 1
        # ...and a create whose answer was lost is found again by its exact item code, not created twice.
        lost = await card()
        whatnot.fail("POST", r"^/products$", 500, after_effect=True)
        detail = await refused(publish(lost), 502)
        assert detail["reason"] == "WHATNOT_WRITE_OUTCOME_UNKNOWN"
        orphan = await link(lost)
        assert (orphan["state"], orphan["whatnot_product_id"]) == ("ERROR", None)
        assert len(whatnot.by_sku(lost["sku"])) == 1 and whatnot.count("POST", r"^/products$") == 2
        retried = await publish(lost)
        assert retried["status"] == "LIVE" and whatnot.by_sku(lost["sku"]) == [retried["whatnot_product_id"]]
        assert whatnot.count("POST", r"^/products$") == 2, "the retry created a second product"
        # Two products already carrying one item code: ambiguous, so refuse.
        twin = await card()
        whatnot.fail("POST", r"^/products$", 500, after_effect=True)
        await refused(publish(twin), 502)
        copy = whatnot._new_id()
        whatnot.products[copy] = {"id": copy, "external_id": twin["sku"]}
        detail = await refused(publish(twin), 409)
        assert detail["reason"] == "WHATNOT_CONFLICT" and (await link(twin))["state"] == "ERROR"
        print("C duplicate publish: idempotent; lost answer -> same product reused; two matches -> refused")

        # D. Stale version, and the card changing while Whatnot was publishing.
        stale = await card()
        calls = len(whatnot.calls)
        await refused(publish(stale, at_version=(await version(stale)) + 1), 409)
        assert len(whatnot.calls) == calls and await link(stale) is None

        def change_card():
            asyncio.get_event_loop().create_task(db.execute(
                "update tcg.inventory_items set store_price_minor=store_price_minor+100, version=version+1 "
                "where id=$1", stale["item"]))

        price_before = await db.fetchval("select store_price_minor from tcg.inventory_items where id=$1", stale["item"])
        whatnot.before[("POST", r"^/merchandising/products/")] = change_card
        await asyncio.sleep(0)
        detail = await refused(publish(stale), 409)
        moved = await link(stale)
        assert moved["state"] == "ERROR" and moved["last_error_code"] == "INVENTORY_CHANGED_DURING_PUBLISH", moved
        assert whatnot.quantity(moved["whatnot_product_id"]) == 0, "a stale listing was left on sale"
        assert await db.fetchval("select store_price_minor from tcg.inventory_items where id=$1",
                                 stale["item"]) == price_before + 100
        print("D stale version: refused with no call; card changed mid-publish: listing zeroed, link ERROR")

        # E. Wrong owner: the founder cannot publish (or learn about) the seller's card, and vice versa.
        other = await card()
        calls = len(whatnot.calls)
        assert await refused(publish(other, user=admin), 404) == "Inventory item not found"
        founder_card = await card(founder)
        await refused(publish(founder_card, user=world.seller_user), 404)
        assert len(whatnot.calls) == calls and await link(other) is None and await link(founder_card) is None
        print("E wrong owner: 404, nothing written, no outbound call")

        # F. Whatnot 429 / 5xx, and a half-finished publish is undone.
        whatnot.fail("PATCH", r"/variants$", 429, headers={"Retry-After": "1"})
        whatnot.fail("POST", r"^/inventory/set$", 503)
        slow = await publish(other)
        assert slow["status"] == "LIVE" and whatnot.on_sale(slow["whatnot_product_id"])
        broken = await card()
        whatnot.fail("POST", r"^/merchandising/products/", 500, times=10)
        detail = await refused(publish(broken), 502)
        assert detail["reason"] == "WHATNOT_SERVER_ERROR"
        half = await link(broken)
        assert half["state"] == "ERROR" and half["last_error_code"] == "PUBLISH:WHATNOT_SERVER_ERROR"
        assert whatnot.quantity(half["whatnot_product_id"]) == 0 and not whatnot.on_sale(half["whatnot_product_id"])
        whatnot.failures.clear()
        whatnot.fail("POST", r"^/merchandising/products/", 422, body={"type": "invalid-parameter", "status": 422})
        detail = await refused(publish(broken), 409)
        assert detail["reason"] == "WHATNOT_REQUEST_REJECTED" and whatnot.quantity(half["whatnot_product_id"]) == 0
        fixed = await publish(broken)
        assert fixed["status"] == "LIVE" and fixed["whatnot_product_id"] == half["whatnot_product_id"]
        assert len(whatnot.by_sku(broken["sku"])) == 1
        print("F 429 and 503 retried to success; failed publish rolled back to quantity 0; retry reuses the product")

        # G. A Whatnot sale takes the card off Shopify and eBay.
        sold = first
        order_id = whatnot.buy(product)
        response, sold_hook = await hook(order_id)
        assert response.status_code == 204 and await event(sold_hook) == "PROCESSED"
        after = await state(sold)
        assert (after["status"], after["whatnot"], after["shopify"], after["ebay"], after["ebay_reason"],
                after["sales"]) == ("SOLD", "SOLD", "SOLD", "WITHDRAWN", "WHATNOT_SOLD", 1), after
        assert store.quantity[sold["shopify"]["inventory_item"]] == 0
        assert store.status[sold["shopify"]["product"]] == "DRAFT" and ebay.live[sold["offer"]] is None
        order = await db.fetchrow("select o.id, o.source, o.status, oi.owner_id from tcg.orders o join tcg.order_items oi "
                                  "on oi.order_id=o.id where o.source_reference=$1", order_id)
        assert (order["source"], order["status"], order["owner_id"]) == ("WHATNOT", "PAID", seller)
        assert await ledger(sold) == {"SALE_REVENUE": 1500, "COMMISSION": -150}
        linked = await db.fetchrow("select * from tcg.whatnot_order_item_links where whatnot_order_id=$1", order_id)
        assert (linked["inventory_id"], linked["owner_id"], linked["whatnot_product_id"]) == (
            sold["item"], seller, product)
        print("G Whatnot sale: order WHATNOT for the right owner, 15.00 sale - 1.50 commission, "
              "Shopify 0 and off sale, eBay withdrawn (WHATNOT_SOLD)")

        # H. Duplicate webhook, and the same order under a new id.
        calls, shopify_calls = len(whatnot.calls), len(store.calls)
        body, headers = whatnot.webhook(order_id, webhook_id=sold_hook)
        assert (await http.post("/api/v1/whatnot/webhooks", content=body, headers=headers)).status_code == 204
        await whatnot_sales.drain_background()
        assert len(whatnot.calls) == calls and len(store.calls) == shopify_calls
        tampered, headers = whatnot.webhook(whatnot.buy("998"), webhook_id=sold_hook)
        assert (await http.post("/api/v1/whatnot/webhooks", content=tampered, headers=headers)).status_code == 409
        response, second_hook = await hook(order_id, topic="orders.updated")
        assert response.status_code == 204 and await event(second_hook) == "PROCESSED"
        assert await state(sold) == after and await ledger(sold) == {"SALE_REVENUE": 1500, "COMMISSION": -150}
        assert await db.fetchval("select count(*) from tcg.orders where source_reference=$1", order_id) == 1
        print("H duplicate webhook: no call, no second order; same id with another body refused; "
              "orders.updated for a recorded order changes nothing")

        # I. Signatures.
        victim = await listed()
        attack = whatnot.buy(victim["product"])
        calls = len(whatnot.calls)
        body, headers = whatnot.webhook(attack, secret="wn_wh_" + base64.b64encode(b"x" * 32).decode())
        assert (await http.post("/api/v1/whatnot/webhooks", content=body, headers=headers)).status_code == 401
        body, headers = whatnot.webhook(attack)
        for missing in ("webhook-id", "webhook-timestamp", "webhook-signature"):
            partial = {key: value for key, value in headers.items() if key != missing}
            assert (await http.post("/api/v1/whatnot/webhooks", content=body, headers=partial)).status_code == 401
        assert (await http.post("/api/v1/whatnot/webhooks", content=body + b" ", headers=headers)).status_code == 401
        body, headers = whatnot.webhook(attack, timestamp=1_700_000_000)
        assert (await http.post("/api/v1/whatnot/webhooks", content=body, headers=headers)).status_code == 401
        body, headers = whatnot.webhook(attack, seller_id="7654321")
        assert (await http.post("/api/v1/whatnot/webhooks", content=body, headers=headers)).status_code == 409
        await whatnot_sales.drain_background()
        assert len(whatnot.calls) == calls and (await state(victim))["sales"] == 0
        assert await db.fetchval("select count(*) from tcg.whatnot_webhook_events where whatnot_order_id=$1",
                                 attack) == 0
        response, _ = await hook(attack)                    # the genuine delivery still works
        assert response.status_code == 204 and (await state(victim))["status"] == "SOLD"
        print("I wrong secret, missing header, altered body, stale timestamp: 401; other seller: 409; "
              "nothing stored, nothing called")

        # J. A sale elsewhere takes the card off Whatnot.
        on_shopify = await listed()
        response = await shopify_hook("orders/paid", shopify_order(on_shopify, 1), "wn-1-paid")
        assert response.status_code == 200 and response.json()["action"] == "PAID_ORDER_RECORDED", response.text
        after = await state(on_shopify)
        assert (after["status"], after["whatnot"], after["whatnot_reason"], after["sales"]) == (
            "SOLD", "WITHDRAWN", "SHOPIFY_SOLD", 1), after
        assert whatnot.quantity(on_shopify["product"]) == 0 and not whatnot.on_sale(on_shopify["product"])
        on_ebay = await listed()
        assert (await ebay_notify("12-001", [on_ebay])).status_code == 204
        after = await state(on_ebay)
        assert (after["status"], after["whatnot"], after["whatnot_reason"], after["sales"]) == (
            "SOLD", "WITHDRAWN", "EBAY_SOLD", 1), after
        assert whatnot.quantity(on_ebay["product"]) == 0
        # Whatnot is down right after a Shopify sale: Shopify is told to send again, the founder is told.
        down = await listed()
        whatnot.fail("POST", r"^/inventory/set$", 503, times=10)
        response = await shopify_hook("orders/paid", shopify_order(down, 2), "wn-2-paid")
        assert response.status_code == 502 and response.json()["error_code"] == "CROSS_CHANNEL_WHATNOT_ERROR"
        failed = await state(down)
        assert (failed["status"], failed["whatnot"], failed["whatnot_error"], failed["sales"]) == (
            "SOLD", "ERROR", "CROSS_CHANNEL:SHOPIFY_SOLD", 1), failed
        assert whatnot.quantity(down["product"]) == 1 and await alerts("SALE_WHATNOT_NOT_UPDATED") == 1
        whatnot.failures.clear()
        response = await shopify_hook("orders/paid", shopify_order(down, 2), "wn-2-paid")
        assert response.status_code == 200, response.text
        fixed = await state(down)
        assert (fixed["whatnot"], fixed["whatnot_reason"], fixed["sales"]) == ("WITHDRAWN", "SHOPIFY_SOLD", 1)
        assert whatnot.quantity(down["product"]) == 0 and await alerts("SALE_WHATNOT_NOT_UPDATED") == 0
        # Whatnot is down right after an eBay sale: the eBay sale stands, the founder is told.
        down_ebay = await listed()
        whatnot.fail("POST", r"^/inventory/set$", 503, times=10)
        assert (await ebay_notify("12-002", [down_ebay])).status_code == 204
        assert (await state(down_ebay))["whatnot"] == "ERROR" and await alerts("SALE_WHATNOT_NOT_UPDATED") == 1
        whatnot.failures.clear()
        # eBay sending the notification again changes nothing (the order is already recorded)...
        assert (await ebay_notify("12-002", [down_ebay])).status_code == 204
        assert whatnot.quantity(down_ebay["product"]) == 1 and await alerts("SALE_WHATNOT_NOT_UPDATED") == 1
        # ...so the reconciliation pass is what finishes the job and closes the alert.
        swept = await whatnot_sales.reconcile_whatnot_orders(pool)
        assert swept["stock_withdrawn"] >= 1 and swept["stock_failed"] == 0, swept
        fixed = await state(down_ebay)
        assert (fixed["status"], fixed["whatnot"], fixed["whatnot_reason"], fixed["sales"]) == (
            "SOLD", "WITHDRAWN", "NOT_FOR_SALE", 1), fixed
        assert whatnot.quantity(down_ebay["product"]) == 0 and await alerts("SALE_WHATNOT_NOT_UPDATED") == 0
        # A second pass finds nothing left to do and makes no stock call.
        before = whatnot.count("POST", "/inventory/set")
        again = await whatnot_sales.reconcile_whatnot_orders(pool)
        assert again["stock_checked"] == 0 and whatnot.count("POST", "/inventory/set") == before, again
        print("J Shopify sale and eBay sale: Whatnot quantity 0 (read back), link WITHDRAWN; "
              "Whatnot down -> 502 to Shopify, alert, re-send finishes and closes it; "
              "after an eBay sale the reconciliation pass finishes it and closes the alert")

        # K. A held Shopify order hides the listing; a cancellation puts it back.
        held = await listed()
        assert (await shopify_hook("orders/create", shopify_order(held, 3), "wn-3-create")).status_code == 200
        during = await state(held)
        assert (during["status"], during["whatnot"], during["whatnot_reason"]) == (
            "RESERVED", "WITHDRAWN", "SHOPIFY_RESERVED"), during
        assert whatnot.quantity(held["product"]) == 0
        assert (await shopify_hook("orders/cancelled", shopify_order(held, 3), "wn-3-cancel")).status_code == 200
        back = await state(held)
        assert (back["status"], back["whatnot"], back["whatnot_reason"], back["sales"]) == (
            "APPROVED", "LIVE", None, 0), back
        assert whatnot.quantity(held["product"]) == 1 and whatnot.on_sale(held["product"])
        print("K unpaid Shopify order: Whatnot hidden; cancelled: Whatnot back at quantity 1")

        # L. Late Whatnot order for a card already sold elsewhere: never sold twice.
        late = await listed()
        late_order = whatnot.buy(late["product"])           # bought on Whatnot...
        assert (await ebay_notify("12-003", [late])).status_code == 204   # ...but the eBay sale arrives first
        before = await state(late)
        assert (before["status"], before["sales"], before["whatnot"]) == ("SOLD", 1, "WITHDRAWN")
        response, late_hook = await hook(late_order)
        assert response.status_code == 204 and await event(late_hook) == "FAILED"
        after = await state(late)
        assert (after["status"], after["sales"], after["whatnot"]) == ("SOLD", 1, "ERROR"), after
        assert after["whatnot_error"] == "CHANNEL_CONFLICT_SOLD", after
        assert await db.fetchval("select count(*) from tcg.orders where source_reference=$1", late_order) == 0
        assert await ledger(late) == {"SALE_REVENUE": 1799, "SHIPPING_REVENUE": 290, "COMMISSION": -180} \
            or (await ledger(late))["SALE_REVENUE"] == 1799
        assert await alerts("WHATNOT_ORDER_CONFLICT", late_order) == 1
        severity = await db.fetchval("select severity from tcg.action_required_items where code=$1 "
                                     "and metadata->>'order_reference'=$2", "WHATNOT_ORDER_CONFLICT", late_order)
        assert severity == "CRITICAL"
        tries = whatnot.count("GET", rf"^/orders/{late_order}$")
        await whatnot_sales.reconcile_whatnot_orders(pool)  # a conflict is for a person, not for retries
        assert whatnot.count("GET", rf"^/orders/{late_order}$") == tries and (await state(late))["sales"] == 1
        print("L late Whatnot order for a card sold on eBay: no order, no ledger row, link ERROR, "
              "CRITICAL founder alert, not retried")

        # M. Invalid provider data is never recorded.
        two = await listed()
        double = whatnot.buy(two["product"], quantity=2)
        response, double_hook = await hook(double)
        assert response.status_code == 204 and await event(double_hook) == "FAILED"
        dollars = whatnot.buy(two["product"], currency="USD")
        await hook(dollars)
        unmanaged = whatnot.buy("424242")
        await hook(unmanaged)
        whatnot.orders[weird := whatnot.buy(two["product"])]["status"] = "something_new"
        await hook(weird)
        for reference in (double, dollars, unmanaged, weird):
            assert await db.fetchval("select count(*) from tcg.orders where source_reference=$1", reference) == 0
            assert await alerts("WHATNOT_ORDER_NOT_RECORDED", reference) == 1, reference
        assert (await state(two))["status"] == "APPROVED" and (await state(two))["sales"] == 0
        body, headers = whatnot.webhook(double)
        junk = json.dumps({"type": "orders.created", "data": {"id": "not a valid id"}, "seller_id": SELLER_ID}).encode()
        from whatnot_fake import sign
        headers["webhook-signature"] = sign(junk, webhook_id=headers["webhook-id"],
                                            timestamp=headers["webhook-timestamp"])
        assert (await http.post("/api/v1/whatnot/webhooks", content=junk, headers=headers)).status_code == 400
        await db.execute("update tcg.whatnot_webhook_events set status='IGNORED' where whatnot_order_id=any($1)",
                         [double, dollars, unmanaged, weird])
        print("M two of a card, dollars, an unmanaged product, an unknown status: nothing recorded, founder alerted")

        # N. Partial failure: Shopify is down right after a Whatnot sale.
        partial = await listed()
        partial_order = whatnot.buy(partial["product"])
        store.fail = 1
        response, partial_hook = await hook(partial_order)
        assert response.status_code == 204 and await event(partial_hook) == "FAILED"
        mid = await state(partial)
        assert (mid["status"], mid["whatnot"], mid["sales"]) == ("SOLD", "SOLD", 1), mid
        assert store.quantity[partial["shopify"]["inventory_item"]] == 1, "fake should still show stock"
        assert await alerts("WHATNOT_SALE_SHOPIFY_NOT_UPDATED", partial_order) == 1
        rows = len(await world.ledger(partial["item"]))
        counts = await whatnot_sales.reconcile_whatnot_orders(pool)
        assert counts["events_retried"] >= 1, counts
        assert store.quantity[partial["shopify"]["inventory_item"]] == 0 and ebay.live[partial["offer"]] is None
        assert await event(partial_hook) == "PROCESSED" and len(await world.ledger(partial["item"])) == rows
        assert await alerts("WHATNOT_SALE_SHOPIFY_NOT_UPDATED", partial_order) == 0
        assert (await state(partial))["sales"] == 1
        # eBay down instead: same shape.
        partial_ebay = await listed()
        ebay_order = whatnot.buy(partial_ebay["product"])
        ebay.fail_withdraw = 1
        _, ebay_hook = await hook(ebay_order)
        assert await event(ebay_hook) == "FAILED" and await alerts("WHATNOT_SALE_EBAY_NOT_UPDATED", ebay_order) == 1
        assert store.quantity[partial_ebay["shopify"]["inventory_item"]] == 0
        await whatnot_sales.reconcile_whatnot_orders(pool)
        assert ebay.live[partial_ebay["offer"]] is None and await event(ebay_hook) == "PROCESSED"
        assert await alerts("WHATNOT_SALE_EBAY_NOT_UPDATED", ebay_order) == 0
        print("N Shopify (or eBay) down after a Whatnot sale: sale kept once, alert, reconciliation finishes, alert closed")

        # O. Pending orders wait; the poll finds an order whose webhook never arrived.
        waiting = await listed()
        pending_order = whatnot.buy(waiting["product"], status="pending")
        response, pending_hook = await hook(pending_order)
        assert response.status_code == 204 and await event(pending_hook) == "RECEIVED"
        assert (await state(waiting))["sales"] == 0
        whatnot.orders[pending_order]["status"] = "pending_fulfillment"
        await whatnot_sales.reconcile_whatnot_orders(pool)
        assert (await state(waiting))["status"] == "SOLD" and await event(pending_hook) == "PROCESSED"
        silent = await listed()
        silent_order = whatnot.buy(silent["product"])       # no webhook at all
        counts = await whatnot_sales.reconcile_whatnot_orders(pool)
        assert counts["orders_processed"] >= 1 and counts["failed"] == 0, counts
        after = await state(silent)
        assert (after["status"], after["whatnot"], after["ebay"], after["sales"]) == ("SOLD", "SOLD", "WITHDRAWN", 1)
        assert store.quantity[silent["shopify"]["inventory_item"]] == 0
        calls = len(whatnot.calls)
        counts = await whatnot_sales.reconcile_whatnot_orders(pool)
        assert counts["orders_processed"] == 0 and len(whatnot.calls) == calls + 1, counts  # one page read only
        print("O pending order waits and is recorded once Whatnot confirms it; a missed webhook is caught by the poll")

        # P. Fees, from Whatnot's financial report.
        async def fee_rows(reference):
            return [dict(row) for row in await db.fetch(
                """select le.amount_minor, le.funds_status, le.owner_id, le.source_key
                   from tcg.financial_ledger_entries le join tcg.orders o on o.id=le.order_id
                   where o.source_reference=$1 and le.entry_type='PLATFORM_FEE'""", reference)]

        whatnot.report_ready = False
        counts = await whatnot_fees.reconcile_whatnot_order_fees(pool, admin, sleep=_no_sleep)
        assert counts["waiting"] == counts["lines"] > 0 and counts["recorded"] == 0, counts
        whatnot.report_ready = True
        whatnot.earnings(order_id, first["sku"], price="15.00")             # 0.20+0.04+0.10+0.02 = 0.36
        whatnot.earnings(silent_order, silent["sku"], price="14.00")        # price is not the recorded sale
        whatnot.earnings(partial_order, partial["sku"], price="15.00", currency="USD")
        whatnot.earnings(ebay_order, partial_ebay["sku"], price="15.00", coupon="-1.00")
        whatnot.earnings(pending_order, "SOME-OTHER-SKU", price="15.00")    # not this card's row
        counts = await whatnot_fees.reconcile_whatnot_order_fees(pool, admin, sleep=_no_sleep)
        assert counts["recorded"] == 1 and counts["failed"] == 0, counts
        item_link = await db.fetchval("select whatnot_order_item_id from tcg.whatnot_order_item_links "
                                      "where whatnot_order_id=$1", order_id)
        assert await fee_rows(order_id) == [{"amount_minor": -36, "funds_status": "PENDING", "owner_id": seller,
                                             "source_key": f"whatnot-fee:{order_id}:{item_link}"}]
        assert await ledger(first) == {"SALE_REVENUE": 1500, "COMMISSION": -150, "PLATFORM_FEE": -36}
        for reference in (silent_order, partial_order, ebay_order):
            assert await fee_rows(reference) == [] and await alerts("WHATNOT_FEE_NOT_RECORDED", reference) == 1
        assert await fee_rows(pending_order) == [] and await alerts("WHATNOT_FEE_NOT_RECORDED", pending_order) == 0
        reports = whatnot.count("POST", r"^/reports$")
        again = await whatnot_fees.reconcile_whatnot_order_fees(pool, admin, sleep=_no_sleep)
        assert again["recorded"] == 0 and len(await fee_rows(order_id)) == 1
        assert len(whatnot.reports) == 1 and whatnot.count("POST", r"^/reports$") == reports + 1
        both = await asyncio.gather(*(whatnot_fees.reconcile_whatnot_order_fees(pool, admin, sleep=_no_sleep)
                                      for _ in range(2)))
        assert sum(run["recorded"] for run in both) == 0 and len(await fee_rows(order_id)) == 1
        # A corrected report row is picked up and closes the alert.
        whatnot.report_rows = [row for row in whatnot.report_rows if row["order_id"] != silent_order]
        whatnot.earnings(silent_order, silent["sku"], price="15.00", commission="1.20", tax="0.24",
                         processing="0.45", processing_tax="0.09")          # positive figures: size is used
        counts = await whatnot_fees.reconcile_whatnot_order_fees(pool, admin, sleep=_no_sleep)
        assert counts["recorded"] == 1 and (await fee_rows(silent_order))[0]["amount_minor"] == -198
        assert await alerts("WHATNOT_FEE_NOT_RECORDED", silent_order) == 0
        settings.whatnot_fee_recording_enabled = False
        calls = len(whatnot.calls)
        assert await whatnot_fees.run_whatnot_fee_pass(pool, admin) == {} and len(whatnot.calls) == calls
        settings.whatnot_fee_recording_enabled = True
        print("P fee 0.36 recorded once from the report (replay and two runs at once write nothing more); "
              "wrong price, dollars, coupon: nothing written, founder alerted; missing row waits")

        # Q. The seller's money.
        sold_item = await db.fetchval("select oi.id from tcg.order_items oi where oi.inventory_id=$1", first["item"])
        posted = await order_posting.record_posted(
            pool, world.seller_user, "test:posted", sold_item,
            order_posting.PostedRequest(tracking_number="RM123456789GB", carrier="Royal Mail"),
            owner_id=seller, founder=False)
        assert posted["state"] == "POSTED" and posted["fulfilment"]["tracking_number"] == "RM123456789GB"
        await db.execute("select set_config('tcg.user_id',$1,false)", str(admin))
        await db.execute("update tcg.order_item_fulfilments set posted_at=now()-interval '11 days', "
                         "delivered_at=now()-interval '9 days', delivered_source='CARRIER' where order_item_id=$1",
                         sold_item)
        await db.execute("select set_config('tcg.user_id','',false)")
        await sale_reconciliation.reconcile_sales(pool, admin)
        assert await db.fetchval("select shipping_cost_source from tcg.order_item_reconciliations "
                                 "where order_item_id=$1", sold_item) == sale_reconciliation.POSTAGE_SOURCE
        await funds_release.release_due_funds(pool, admin)
        await funds_release.release_due_funds(pool, admin)

        async def balances(order_item):
            return {row["funds_status"]: row["total"] for row in await db.fetch(
                "select funds_status,sum(amount_minor)::bigint total from tcg.financial_ledger_entries "
                "where order_item_id=$1 group by 1", order_item)}

        assert await balances(sold_item) == {"PENDING": 0, "AVAILABLE": 1500 - 150 - 36}
        # A sale whose fee is not confirmed is never released, however long ago it was delivered.
        unpaid_item = await db.fetchval("select oi.id from tcg.order_items oi where oi.inventory_id=$1",
                                        partial["item"])
        await db.execute("select set_config('tcg.user_id',$1,false)", str(admin))
        await db.execute(
            """insert into tcg.order_item_fulfilments(order_item_id,owner_id,who_posted,posted_at,delivered_at,
                 delivered_source,created_by_user_id)
               values($1,$2,'SELF',now()-interval '11 days',now()-interval '9 days','CARRIER',$3)""",
            unpaid_item, seller, admin)
        await db.execute("select set_config('tcg.user_id','',false)")
        await sale_reconciliation.reconcile_sales(pool, admin)
        await funds_release.release_due_funds(pool, admin)
        assert "AVAILABLE" not in await balances(unpaid_item)
        print("Q posted with tracking, delivered, released once: 13.14 = 15.00 - 1.50 commission - 0.36 fee; "
              "no fee confirmed -> not released")

        # R. Whatnot cancels a sale Drop Rate recorded: the money is held for a person.
        held_item = await db.fetchval("select oi.id from tcg.order_items oi where oi.inventory_id=$1", silent["item"])
        await db.execute("select set_config('tcg.user_id',$1,false)", str(admin))
        await db.execute(
            """insert into tcg.order_item_fulfilments(order_item_id,owner_id,who_posted,posted_at,delivered_at,
                 delivered_source,created_by_user_id)
               values($1,$2,'SELF',now()-interval '11 days',now()-interval '9 days','CARRIER',$3)""",
            held_item, seller, admin)
        await db.execute("select set_config('tcg.user_id','',false)")
        whatnot.orders[silent_order]["status"] = "cancelled"
        response, _ = await hook(silent_order, topic="orders.updated")
        assert response.status_code == 204
        assert await alerts("WHATNOT_ORDER_CANCELLED_AFTER_SALE", silent_order) == 1
        assert (await state(silent))["status"] == "SOLD", "nothing is undone automatically"
        await sale_reconciliation.reconcile_sales(pool, admin)
        await funds_release.release_due_funds(pool, admin)
        assert "AVAILABLE" not in await balances(held_item), "money for a cancelled Whatnot order was released"
        from app import auto_payouts
        assert await db.fetchval(auto_payouts.OPEN_PROBLEMS_SQL, seller, list(auto_payouts.PROBLEM_CODES)) \
            == "WHATNOT_ORDER_CANCELLED_AFTER_SALE"
        print("R cancelled on Whatnot after the sale: CRITICAL alert, release and payout held, nothing undone silently")

        # S. The owner takes a card off sale: it leaves Whatnot.
        mine = await listed()
        await db.execute("update tcg.inventory_items set sale_intent='PERSONAL_COLLECTION', version=version+1 "
                         "where id=$1", mine["item"])
        await whatnot_sales.withdraw_whatnot_for_inventory(pool, [str(mine["item"])], reason="PERSONAL_COLLECTION")
        after = await state(mine)
        assert (after["whatnot"], after["whatnot_reason"]) == ("WITHDRAWN", "PERSONAL_COLLECTION")
        assert whatnot.quantity(mine["product"]) == 0
        calls = len(whatnot.calls)
        await whatnot_sales.withdraw_whatnot_for_inventory(pool, [str(mine["item"])], reason="PERSONAL_COLLECTION")
        assert len(whatnot.calls) == calls, "a second withdrawal called Whatnot again"
        print("S personal collection: Whatnot quantity 0, link WITHDRAWN; repeating it does nothing")

        assert whatnot.tokens_seen == {f"Bearer {TOKEN}"}
        assert await db.fetchval(
            "select count(*) from tcg.order_items oi join tcg.orders o on o.id=oi.order_id "
            "where o.source='WHATNOT' and oi.owner_id is distinct from "
            "(select owner_id from tcg.inventory_items i where i.id=oi.inventory_id)") == 0
        twice = await db.fetchval(
            "select count(*) from (select inventory_id from tcg.order_items oi join tcg.orders o on o.id=oi.order_id "
            "where o.status='PAID' group by inventory_id having count(*)>1) sold_twice")
        assert twice == 0, "a card was sold twice"
        print("Whatnot channel PostgreSQL: all scenarios passed; no card sold twice; every Whatnot sale "
              "belongs to the card's own owner")
    finally:
        await pool.close()
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
