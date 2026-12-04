"""Disposable PostgreSQL journey: a seller-published card is ordered, paid for, refunded or cancelled.

Plan 16 WP-A1 step 3. Since sellers publish their own cards (#1154) the
Shopify link's creator can be a seller; #1160 made the order webhooks fall
back to the configured system admin. This drives the real
``process_shopify_webhook`` against production's order-path tables, money
triggers and stock guards (``tests/fixtures/shopify_order_schema.sql``):

A. paid before created (the order Shopify has actually sent on every live
   order so far): sale recorded, created is a no-op, refund reverses it;
B. created then paid: the card is reserved, then sold;
C. created then cancelled: the reservation is released and the card is back on sale;
plus: with no system admin configured a seller-created link fails closed.

Run in CI by .github/workflows/shopify-order-journey.yml.
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import asyncpg

from app import shopify_pipeline
from app.db import _init_connection
from app.shopify_pipeline import ShopifyProcessingError, process_shopify_webhook

SCHEMA = Path(__file__).resolve().parent / "fixtures" / "shopify_order_schema.sql"
SHOP = "fqu56y-hm.myshopify.com"
LOCATION = "gid://shopify/Location/40"
PRICE_MINOR = 450  # £4.50; 10% commission = 45


def order_payload(n: int, *, price="4.50"):
    return {
        "id": 820982911946154500 + n,
        "name": f"#DR100{n}",
        "currency": "GBP",
        "created_at": "2026-11-29T10:00:00Z",
        "processed_at": "2026-11-29T10:00:05Z",
        "line_items": [{
            "id": 466157049 + n,
            "variant_id": 7002 + 10 * n,
            "product_id": 7001 + 10 * n,
            "quantity": 1,
            "price": price,
            "total_discount": "0.00",
        }],
        "shipping_address": {"country_code": "GB"},
        "shipping_lines": [{"title": "Royal Mail Tracked 48", "price": "3.95", "discounted_price": "3.95"}],
    }


def refund_payload(n: int, refund_id: int):
    return {
        "id": refund_id,
        "order_id": 820982911946154500 + n,
        "created_at": "2026-11-30T09:00:00Z",
        "processed_at": "2026-11-30T09:00:00Z",
        "note": "Buyer changed their mind",
        "refund_line_items": [{
            "line_item_id": 466157049 + n, "quantity": 1, "subtotal": "4.50", "restock_type": "no_restock",
        }],
    }


async def webhook(db, topic, payload, webhook_id):
    """What routes/shopify.py does: one transaction per event, no user set beforehand."""

    async with db.transaction():
        return await process_shopify_webhook(db, topic=topic, payload=payload, webhook_id=webhook_id)


class Journey:
    def __init__(self, db):
        self.db = db
        self.admin, self.founder, self.seller_user, self.seller = uuid4(), uuid4(), uuid4(), uuid4()

    async def seed_accounts(self):
        db = self.db
        await db.execute("insert into auth.users(id,email,email_confirmed_at) values($1,'a@test.invalid',now()),"
                         "($2,'s@test.invalid',now())", self.admin, self.seller_user)
        await db.execute("insert into tcg.owners(id,display_name,owner_type,commission_bps,founder_slot) "
                         "values($1,'Founder','FOUNDER',0,1)", self.founder)
        await db.execute("insert into tcg.owners(id,display_name,owner_type,commission_bps) "
                         "values($1,'Seller','CONSIGNOR',1000)", self.seller)
        await db.execute("insert into tcg.owner_memberships(user_id,owner_id,role) "
                         "values($1,$2,'PLATFORM_ADMIN'),($3,$4,'OWNER')",
                         self.admin, self.founder, self.seller_user, self.seller)
        await db.execute("insert into tcg.founder_app_accounts(user_id,owner_id,founder_slot) values($1,$2,1)",
                         self.admin, self.founder)
        await db.execute("select set_config('tcg.user_id',$1,false)", str(self.admin))
        assert await db.fetchval("select tcg.is_platform_admin()")
        await db.execute("select set_config('tcg.user_id',$1,false)", str(self.seller_user))
        assert not await db.fetchval("select tcg.is_platform_admin()")
        await db.execute("select set_config('tcg.user_id','',false)")

    async def seller_listed_card(self, n: int):
        """An APPROVED seller card with a PUBLISHED Shopify link whose creator is the seller."""

        db = self.db
        catalogue = await db.fetchval(
            "insert into tcg.catalogue_products(identity_key,product_type,game,name,set_name) "
            "values($1,'CARD','Pokemon','Pikachu','Base Set') returning id", f"journey:{n}")
        item = await db.fetchval(
            "insert into tcg.inventory_items(inventory_code,catalogue_id,owner_id,status,sale_intent,"
            "store_price_minor,condition,identity_confirmed) "
            "values($1,$2,$3,'APPROVED','FOR_SALE',$4,'Near Mint',true) returning id",
            f"INV-PKM-J{n}", catalogue, self.seller, PRICE_MINOR)
        await db.execute(
            """insert into tcg.shopify_inventory_links(inventory_id,owner_id,created_by_user_id,listing_key,
                 allocation_priority,shop_domain,shopify_product_gid,shopify_variant_gid,shopify_inventory_item_gid,
                 shopify_location_gid,sku,sync_state,test_mode,synced_price_minor)
               values($1,$2,$3,$4,1,$5,$6,$7,$8,$9,$10,'PUBLISHED',false,$11)""",
            item, self.seller, self.seller_user, f"inventory:{item}", SHOP,
            f"gid://shopify/Product/{7001 + 10 * n}", f"gid://shopify/ProductVariant/{7002 + 10 * n}",
            f"gid://shopify/InventoryItem/{7003 + 10 * n}", LOCATION, f"INV-PKM-J{n}", PRICE_MINOR)
        return item

    async def card_state(self, item):
        row = await self.db.fetchrow(
            """select i.status,l.sync_state,l.reserved_order_reference is not null as reserved
               from tcg.inventory_items i join tcg.shopify_inventory_links l on l.inventory_id=i.id
               where i.id=$1""", item)
        return dict(row)

    async def counts(self):
        return dict(await self.db.fetchrow(
            """select (select count(*) from tcg.orders) orders,(select count(*) from tcg.order_items) items,
                      (select count(*) from tcg.financial_ledger_entries) ledger,
                      (select count(*) from tcg.refund_events) refunds"""))

    async def assert_sale_recorded(self, item, order_reference):
        db = self.db
        order = await db.fetchrow("select * from tcg.orders where source='SHOPIFY' and source_reference=$1",
                                  order_reference)
        assert order is not None and order["status"] == "PAID", order
        order_item = await db.fetchrow("select * from tcg.order_items where order_id=$1", order["id"])
        assert order_item["inventory_id"] == item and order_item["owner_id"] == self.seller
        assert order_item["sale_price_minor"] == PRICE_MINOR and order_item["discount_minor"] == 0
        assert (order_item["commission_bps_snapshot"], order_item["commission_minor"]) == (1000, 45)
        assert await self.card_state(item) == {"status": "SOLD", "sync_state": "SOLD", "reserved": False}
        link = await db.fetchrow("select * from tcg.shopify_order_item_links where order_item_id=$1",
                                 order_item["id"])
        assert link["owner_id"] == self.seller and link["created_by_user_id"] == self.seller_user
        ledger = {r["entry_type"]: dict(r) for r in await db.fetch(
            "select entry_type,amount_minor,funds_status,owner_id from tcg.financial_ledger_entries "
            "where order_item_id=$1", order_item["id"])}
        assert set(ledger) == {"SALE_REVENUE", "COMMISSION"}, ledger
        assert ledger["SALE_REVENUE"]["amount_minor"] == PRICE_MINOR and ledger["COMMISSION"]["amount_minor"] == -45
        assert all(r["owner_id"] == self.seller and r["funds_status"] == "PENDING" for r in ledger.values())
        delivery = await db.fetchrow("select * from tcg.shopify_delivery_accounts where order_id=$1", order["id"])
        assert delivery["customer_shipping_paid_minor"] == 395 and delivery["destination_country"] == "GB"
        # Every finance row was written with the system admin as the database actor, never the seller.
        actors = {r["actor"] for r in await db.fetch(
            "select distinct actor from tcg.audit_events where entity_type in "
            "('orders','order_items','financial_ledger_entries','shopify_delivery_accounts')")}
        assert actors == {str(self.admin)}, actors
        return order, order_item


async def main():
    dsn = os.environ["SHOPIFY_ORDER_JOURNEY_TEST_DSN"]
    url = urlsplit(dsn)
    assert url.hostname in {"127.0.0.1", "localhost"} and url.path == "/shopify_order_journey_test"
    db = await asyncpg.connect(dsn, server_settings={"search_path": "pg_catalog,tcg"})
    try:
        await _init_connection(db)
        assert not await db.fetchval("select exists(select 1 from pg_namespace where nspname='tcg')")
        await db.execute(SCHEMA.read_text(encoding="utf-8"))
        journey = Journey(db)
        await journey.seed_accounts()

        # Fail closed: no system admin configured and the link's creator is a seller.
        shopify_pipeline.get_settings = lambda: SimpleNamespace(catalogue_maintenance_actor_user_id=None)
        item_a = await journey.seller_listed_card(1)
        before = await journey.counts()
        for topic in ("orders/paid", "orders/create"):
            try:
                await webhook(db, topic, order_payload(1), f"wh-noadmin-{topic}")
            except ShopifyProcessingError as exc:
                assert exc.code == "SHOPIFY_ACTOR_NOT_ADMIN", exc.code
            else:
                raise AssertionError(f"{topic} without an admin actor must fail closed")
        assert await journey.counts() == before
        assert await journey.card_state(item_a) == {"status": "APPROVED", "sync_state": "PUBLISHED", "reserved": False}
        print("no system admin: paid and created refused, nothing written")

        shopify_pipeline.get_settings = lambda: SimpleNamespace(catalogue_maintenance_actor_user_id=str(journey.admin))

        # A. Paid before created, as Shopify has sent every live order so far.
        ref_a = str(order_payload(1)["id"])
        paid = await webhook(db, "orders/paid", order_payload(1), "wh-a-paid")
        assert paid["action"] == "PAID_ORDER_RECORDED", paid
        _, order_item_a = await journey.assert_sale_recorded(item_a, ref_a)
        before = await journey.counts()
        assert (await webhook(db, "orders/paid", order_payload(1), "wh-a-paid-2"))["action"] == "ORDER_ALREADY_RECORDED"
        assert (await webhook(db, "orders/create", order_payload(1), "wh-a-create"))["action"] == "ORDER_ALREADY_FINALIZED"
        assert await journey.counts() == before
        refunded = await webhook(db, "refunds/create", refund_payload(1, 909010101), "wh-a-refund")
        assert refunded["status"] == "PROCESSED", refunded
        refund = await db.fetchrow("select * from tcg.refund_events where order_item_id=$1", order_item_a["id"])
        assert refund["amount_minor"] == PRICE_MINOR and refund["owner_id"] == journey.seller
        assert not refund["return_to_stock"]
        totals = {r["entry_type"]: r["total"] for r in await db.fetch(
            "select entry_type,sum(amount_minor)::bigint total from tcg.financial_ledger_entries "
            "where order_item_id=$1 group by 1", order_item_a["id"])}
        assert totals == {"SALE_REVENUE": PRICE_MINOR, "COMMISSION": -45, "REFUND": -PRICE_MINOR,
                          "COMMISSION_REVERSAL": 45}, totals
        assert sum(totals.values()) == 0
        # Shopify retries reuse X-Shopify-Webhook-Id, which routes/shopify.py de-duplicates before
        # processing. A second delivery of the same full refund under a new ID is refused (the item
        # has nothing left to refund) and rolls back: never a second reversal.
        before = await journey.counts()
        try:
            await webhook(db, "refunds/create", refund_payload(1, 909010101), "wh-a-refund-2")
        except ShopifyProcessingError as exc:
            assert exc.code == "REFUND_ALLOCATION_MISMATCH", exc.code
        assert await journey.counts() == before
        assert (await journey.card_state(item_a))["status"] == "SOLD"
        print("A paid->created->refund: sale, commission, refund and commission reversal recorded once; net 0")

        # B. Created then paid: the card is reserved for the order, then sold.
        item_b = await journey.seller_listed_card(2)
        ref_b = str(order_payload(2)["id"])
        created = await webhook(db, "orders/create", order_payload(2), "wh-b-create")
        assert created["action"] == "PENDING_ORDER_RESERVED", created
        assert await journey.card_state(item_b) == {"status": "RESERVED", "sync_state": "PUBLISHED", "reserved": True}
        again = await webhook(db, "orders/create", order_payload(2), "wh-b-create-2")
        assert again["action"] == "PENDING_ORDER_ALREADY_RESERVED", again
        paid = await webhook(db, "orders/paid", order_payload(2), "wh-b-paid")
        assert paid["action"] == "PAID_ORDER_RECORDED", paid
        await journey.assert_sale_recorded(item_b, ref_b)
        print("B created->paid: card reserved, then sold and recorded")

        # C. Created then cancelled: the reservation is released and the card is back on sale.
        item_c = await journey.seller_listed_card(3)
        created = await webhook(db, "orders/create", order_payload(3), "wh-c-create")
        assert created["action"] == "PENDING_ORDER_RESERVED", created
        before = await journey.counts()
        cancelled = await webhook(db, "orders/cancelled", order_payload(3), "wh-c-cancel")
        assert cancelled["action"] == "PENDING_ORDER_RELEASED", cancelled
        assert await journey.card_state(item_c) == {"status": "APPROVED", "sync_state": "PUBLISHED", "reserved": False}
        assert await journey.counts() == before
        print("C created->cancelled: reservation released, card back on sale, no money rows")

        founder_alerts = ("select code,severity,metadata,owner_id,entity_id from tcg.action_required_items "
                          "where code=$1 order by created_at")

        # D. Plan 16 A2: paid at £5.00 while Drop Rate last synced £4.50 -> recorded at the price paid,
        # commission on the price paid, and one alert for the founder.
        item_d = await journey.seller_listed_card(4)
        paid = await webhook(db, "orders/paid", order_payload(4, price="5.00"), "wh-d-paid")
        assert paid["action"] == "PAID_ORDER_RECORDED", paid
        assert paid["items"][0]["price_mismatch"] == {"paid_minor": 500, "synced_minor": PRICE_MINOR}
        order_d = await db.fetchrow("select id from tcg.orders where source_reference=$1", str(order_payload(4)["id"]))
        item_row = await db.fetchrow("select * from tcg.order_items where order_id=$1", order_d["id"])
        assert item_row["inventory_id"] == item_d and item_row["sale_price_minor"] == 500
        assert item_row["commission_minor"] == 50
        totals = {r["entry_type"]: r["amount_minor"] for r in await db.fetch(
            "select entry_type,amount_minor from tcg.financial_ledger_entries where order_item_id=$1", item_row["id"])}
        assert totals == {"SALE_REVENUE": 500, "COMMISSION": -50}, totals
        assert (await journey.card_state(item_d))["status"] == "SOLD"
        alerts = await db.fetch(founder_alerts, "SHOPIFY_ORDER_PRICE_MISMATCH")
        assert len(alerts) == 1 and alerts[0]["owner_id"] == journey.founder and alerts[0]["severity"] == "HIGH"
        assert alerts[0]["entity_id"] == order_d["id"]
        meta = alerts[0]["metadata"]
        assert (meta["paid_minor"], meta["synced_minor"]) == (500, PRICE_MINOR)
        again = await webhook(db, "orders/paid", order_payload(4, price="5.00"), "wh-d-paid-2")
        assert again["action"] == "ORDER_ALREADY_RECORDED"
        assert len(await db.fetch(founder_alerts, "SHOPIFY_ORDER_PRICE_MISMATCH")) == 1
        print("D price mismatch: recorded at the price paid with commission on it, founder alerted once")

        # E. A basket with one of our cards and one item Drop Rate does not manage.
        item_e = await journey.seller_listed_card(5)
        mixed = order_payload(5)
        mixed["line_items"] = mixed["line_items"] + [{
            "id": 77700001, "variant_id": 99999001, "product_id": 99999000, "quantity": 1,
            "price": "12.00", "total_discount": "0.00"}]
        paid = await webhook(db, "orders/paid", mixed, "wh-e-paid")
        assert paid["action"] == "PAID_ORDER_RECORDED" and paid["unmanaged_lines"] == ["77700001"], paid
        assert [i["inventory_id"] for i in paid["items"]] == [str(item_e)]
        assert (await journey.card_state(item_e))["status"] == "SOLD"
        unmanaged = await db.fetch(founder_alerts, "SHOPIFY_UNMANAGED_ORDER_LINE")
        assert len(unmanaged) == 1 and unmanaged[0]["owner_id"] == journey.founder, unmanaged
        assert unmanaged[0]["metadata"]["shopify_line_item_id"] == "77700001"
        assert unmanaged[0]["metadata"]["whole_order"] is False
        print("E mixed basket: our card recorded and taken off sale; the other item credited to nobody, "
              "founder alerted")

        # F. Nothing in the order is ours: ignored (HTTP 200), nothing written.
        before = await journey.counts()
        foreign = dict(order_payload(6), line_items=[{
            "id": 77700002, "variant_id": 99999002, "product_id": 99999003, "quantity": 1,
            "price": "3.00", "total_discount": "0.00"}])
        created = await webhook(db, "orders/create", foreign, "wh-f-orders/create")
        assert created == {"status": "IGNORED", "action": "UNMANAGED_ORDER",
                           "order_reference": str(foreign["id"])}, created
        ignored = await webhook(db, "orders/paid", foreign, "wh-f-orders/paid")
        assert ignored == {"status": "IGNORED", "action": "UNMANAGED_ORDER",
                           "order_reference": str(foreign["id"]), "unmanaged_lines": ["77700002"]}, ignored
        assert await journey.counts() == before
        whole = [a for a in await db.fetch(founder_alerts, "SHOPIFY_UNMANAGED_ORDER_LINE")
                 if a["metadata"]["shopify_line_item_id"] == "77700002"]
        assert len(whole) == 1 and whole[0]["metadata"]["whole_order"] is True, whole
        print("F unmanaged order: no order, no money, nobody credited; founder alerted with the line")

        # G. A second sale of a card that already sold still fails loudly (never 'unmanaged'),
        # and the founder is alerted outside the rolled-back transaction.
        double = dict(order_payload(1), id=820982911946154599)
        before = await journey.counts()
        try:
            await webhook(db, "orders/paid", double, "wh-g-paid")
        except ShopifyProcessingError as exc:
            assert exc.code == "INSUFFICIENT_LINKED_STOCK", exc.code
            await shopify_pipeline.alert_failed_order(db, topic="orders/paid", payload=double, code=exc.code)
        else:
            raise AssertionError("a second sale of a sold card must not be recorded or ignored")
        assert await journey.counts() == before
        critical = await db.fetch(founder_alerts, "SHOPIFY_ORDER_NOT_RECORDED")
        assert len(critical) == 1 and critical[0]["severity"] == "CRITICAL"
        assert critical[0]["owner_id"] == journey.founder
        assert critical[0]["metadata"]["error_code"] == "INSUFFICIENT_LINKED_STOCK"
        await shopify_pipeline.alert_failed_order(db, topic="orders/paid", payload=double, code="INSUFFICIENT_LINKED_STOCK")
        assert len(await db.fetch(founder_alerts, "SHOPIFY_ORDER_NOT_RECORDED")) == 1  # retries update, not duplicate
        print("G double sale: refused, nothing written, founder alerted once")

        print("Shopify order journey PostgreSQL: seller-published card paid, reserved, refunded and cancelled passed")
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
