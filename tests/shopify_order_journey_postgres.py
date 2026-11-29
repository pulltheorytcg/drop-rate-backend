"""Real-schema PostgreSQL journey: a seller-published card sells, is paid for and is refunded.

Plan 16 WP-A1 step 3. Since sellers publish their own cards (#1154) the
Shopify link's creator can be a seller; #1160 made the order webhooks fall
back to the configured system admin. This drives the real
``process_shopify_webhook`` through ``orders/create`` -> ``orders/paid`` ->
``refunds/create`` against the schema built from every migration, with RLS,
triggers and grants in force, connected as the API role ``tcg_api``.

Run in CI by .github/workflows/shopify-order-journey.yml.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import asyncpg

sys.path.insert(0, str(Path(__file__).resolve().parent))

from postgres_full_schema import assert_disposable, build_full_schema  # noqa: E402

from app import shopify_pipeline  # noqa: E402
from app.db import _init_connection  # noqa: E402
from app.shopify_pipeline import ShopifyProcessingError, process_shopify_webhook  # noqa: E402

SHOP = "fqu56y-hm.myshopify.com"
LOCATION = "gid://shopify/Location/40"
PUBLICATION = "gid://shopify/Publication/50"
PRODUCT = "gid://shopify/Product/7001"
VARIANT = "gid://shopify/ProductVariant/7002"
INVENTORY_ITEM = "gid://shopify/InventoryItem/7003"
PRICE_MINOR = 450  # £4.50
ORDER_ID = "820982911946154508"
LINE_ID = "466157049"


def order_payload(**overrides):
    payload = {
        "id": int(ORDER_ID),
        "name": "#DR1001",
        "currency": "GBP",
        "created_at": "2026-11-29T10:00:00Z",
        "processed_at": "2026-11-29T10:00:05Z",
        "line_items": [{
            "id": int(LINE_ID),
            "variant_id": int(VARIANT.rsplit("/", 1)[1]),
            "product_id": int(PRODUCT.rsplit("/", 1)[1]),
            "quantity": 1,
            "price": "4.50",
            "total_discount": "0.00",
        }],
        "shipping_address": {"country_code": "GB"},
        "shipping_lines": [{"title": "Royal Mail Tracked 48", "price": "3.95", "discounted_price": "3.95"}],
    }
    payload.update(overrides)
    return payload


def refund_payload(refund_id="909010101"):
    return {
        "id": int(refund_id),
        "order_id": int(ORDER_ID),
        "created_at": "2026-11-30T09:00:00Z",
        "processed_at": "2026-11-30T09:00:00Z",
        "note": "Buyer changed their mind",
        "refund_line_items": [{
            "line_item_id": int(LINE_ID), "quantity": 1, "subtotal": "4.50", "restock_type": "no_restock",
        }],
    }


async def seed(db, *, admin, founder, seller_user, seller):
    await db.execute("insert into auth.users(id,email,email_confirmed_at) values($1,'admin@test.invalid',now()),"
                     "($2,'seller@test.invalid',now())", admin, seller_user)
    await db.execute("""insert into tcg.owners(id,display_name,owner_type,commission_bps,founder_slot)
                        values($1,'Founder','FOUNDER',0,1)""", founder)
    await db.execute("""insert into tcg.owners(id,display_name,owner_type,commission_bps)
                        values($1,'Seller','CONSIGNOR',1000)""", seller)
    await db.execute("""insert into tcg.owner_memberships(user_id,owner_id,role,active)
                        values($1,$2,'PLATFORM_ADMIN',true),($3,$4,'OWNER',true)""",
                     admin, founder, seller_user, seller)
    await db.execute("insert into tcg.founder_app_accounts(user_id,owner_id,founder_slot) values($1,$2,1)",
                     admin, founder)
    catalogue = await db.fetchval("""insert into tcg.catalogue_products(identity_key,product_type,game,name,set_name)
                                     values('journey:pikachu','CARD','Pokemon','Pikachu','Base Set') returning id""")
    item = await db.fetchval("""insert into tcg.inventory_items(inventory_code,catalogue_id,owner_id,status,
                                  sale_intent,store_price_minor,condition,identity_confirmed)
                                values('INV-PKM-JOURNEY1',$1,$2,'APPROVED','FOR_SALE',$3,'Near Mint',true)
                                returning id""", catalogue, seller, PRICE_MINOR)
    return item


async def as_api(dsn):
    """A connection that behaves like the API pool: tcg_api role, no RLS bypass."""

    connection = await asyncpg.connect(dsn, server_settings={"search_path": "pg_catalog,tcg"})
    await _init_connection(connection)
    await connection.execute("set role tcg_api")
    return connection


async def webhook(connection, topic, payload, webhook_id):
    """What routes/shopify.py does: one transaction per event, no user set."""

    async with connection.transaction():
        return await process_shopify_webhook(connection, topic=topic, payload=payload, webhook_id=webhook_id)


async def counts(db, order_reference=ORDER_ID):
    return dict(await db.fetchrow(
        """select
             (select count(*) from tcg.orders where source_reference=$1) orders,
             (select count(*) from tcg.order_items oi join tcg.orders o on o.id=oi.order_id
               where o.source_reference=$1) order_items,
             (select count(*) from tcg.financial_ledger_entries) ledger,
             (select count(*) from tcg.refund_events) refunds""", order_reference))


async def main():
    dsn = os.environ["FULL_SCHEMA_TEST_DSN"]
    assert_disposable(dsn, "full_schema_test")
    db = await asyncpg.connect(dsn)
    api = None
    try:
        replayed = await build_full_schema(db)
        print(f"schema: {replayed} migrations replayed")
        await _init_connection(db)
        admin, founder, seller_user, seller = uuid4(), uuid4(), uuid4(), uuid4()
        item = await seed(db, admin=admin, founder=founder, seller_user=seller_user, seller=seller)

        # The seller publishes their own card through the real publication functions.
        api = await as_api(dsn)
        await api.execute("select set_config('tcg.user_id',$1,false)", str(seller_user))
        draft = await api.fetchval(
            """select tcg.save_shopify_inventory_draft(
                 $1,$2,$3,$4,null,'req-journey',$5,$6,$7,$8,$9,$10,$11,'INV-PKM-JOURNEY1',$12,false)""",
            item, seller, await db.fetchval("select version from tcg.inventory_items where id=$1", item),
            seller_user, f"inventory:{item}", SHOP, PRODUCT, VARIANT, INVENTORY_ITEM, LOCATION, PUBLICATION,
            PRICE_MINOR)
        draft = json.loads(draft) if isinstance(draft, str) else draft
        published = await api.fetchval(
            "select tcg.mark_shopify_inventory_published($1,$2,$3,$4,null,'req-journey',$5,$6,$7,$8,false)",
            item, seller, await db.fetchval("select version from tcg.inventory_items where id=$1", item),
            seller_user, PRODUCT, VARIANT, INVENTORY_ITEM, PRICE_MINOR)
        published = json.loads(published) if isinstance(published, str) else published
        assert published["sync_state"] == "PUBLISHED", published
        link = await db.fetchrow("select * from tcg.shopify_inventory_links where inventory_id=$1", item)
        assert link["created_by_user_id"] == seller_user and link["synced_price_minor"] == PRICE_MINOR
        await api.execute("select set_config('tcg.user_id','',false)")
        print("seller published own card: link PUBLISHED, created by the seller")

        # Without a configured system admin a seller-created link cannot be processed: fail closed, write nothing.
        shopify_pipeline.get_settings = lambda: SimpleNamespace(catalogue_maintenance_actor_user_id=None)
        before = await counts(db)
        try:
            await webhook(api, "orders/create", order_payload(), "wh-create-0")
        except ShopifyProcessingError as exc:
            assert exc.code == "SHOPIFY_ACTOR_NOT_ADMIN", exc.code
        else:
            raise AssertionError("orders/create without an admin actor must fail closed")
        assert await counts(db) == before
        assert await db.fetchval("select status from tcg.inventory_items where id=$1", item) == "APPROVED"
        print("no system admin configured: refused, nothing written")

        shopify_pipeline.get_settings = lambda: SimpleNamespace(catalogue_maintenance_actor_user_id=str(admin))

        # orders/create reserves the exact card.
        created = await webhook(api, "orders/create", order_payload(), "wh-create-1")
        assert created["action"] == "PENDING_ORDER_RESERVED", created
        assert [x["inventory_id"] for x in created["items"]] == [str(item)]
        state = await db.fetchrow("""select i.status,l.reserved_order_reference,l.reserved_line_reference
                                     from tcg.inventory_items i join tcg.shopify_inventory_links l on l.inventory_id=i.id
                                     where i.id=$1""", item)
        assert dict(state) == {"status": "RESERVED", "reserved_order_reference": ORDER_ID,
                               "reserved_line_reference": LINE_ID}, dict(state)
        again = await webhook(api, "orders/create", order_payload(), "wh-create-2")
        assert again["action"] == "PENDING_ORDER_ALREADY_RESERVED", again
        print("orders/create: card RESERVED; duplicate is idempotent")

        # orders/paid records the sale against the exact item and owner and takes it off sale.
        paid = await webhook(api, "orders/paid", order_payload(), "wh-paid-1")
        assert paid["action"] == "PAID_ORDER_RECORDED", paid
        order = await db.fetchrow("select * from tcg.orders where source='SHOPIFY' and source_reference=$1", ORDER_ID)
        assert order["status"] == "PAID" and order["currency"] == "GBP"
        order_item = await db.fetchrow("select * from tcg.order_items where order_id=$1", order["id"])
        assert order_item["inventory_id"] == item and order_item["owner_id"] == seller
        assert order_item["sale_price_minor"] == PRICE_MINOR and order_item["discount_minor"] == 0
        assert order_item["commission_bps_snapshot"] == 1000
        assert order_item["commission_minor"] == 45, order_item["commission_minor"]
        sold = await db.fetchrow("""select i.status,l.sync_state,l.reserved_order_reference
                                    from tcg.inventory_items i join tcg.shopify_inventory_links l on l.inventory_id=i.id
                                    where i.id=$1""", item)
        assert dict(sold) == {"status": "SOLD", "sync_state": "SOLD", "reserved_order_reference": None}, dict(sold)
        order_link = await db.fetchrow("select * from tcg.shopify_order_item_links where order_item_id=$1",
                                       order_item["id"])
        assert order_link["owner_id"] == seller and order_link["created_by_user_id"] == seller_user
        ledger = [dict(r) for r in await db.fetch(
            """select entry_type,amount_minor,funds_status,owner_id from tcg.financial_ledger_entries
               where order_item_id=$1 order by entry_type""", order_item["id"])]
        print("ledger after paid:", [(r["entry_type"], r["amount_minor"], r["funds_status"]) for r in ledger])
        by_type = {r["entry_type"]: r for r in ledger}
        assert by_type["SALE_REVENUE"]["amount_minor"] == PRICE_MINOR
        assert by_type["COMMISSION"]["amount_minor"] == -45
        assert all(r["owner_id"] == seller and r["funds_status"] == "PENDING" for r in ledger)
        delivery = await db.fetchrow("select * from tcg.shopify_delivery_accounts where order_id=$1", order["id"])
        assert delivery["customer_shipping_paid_minor"] == 395 and delivery["destination_country"] == "GB"
        # The database actor was the system admin, not the seller.
        actors = {r["actor"] for r in await db.fetch(
            "select actor from tcg.audit_events where entity_id=$1 and occurred_at>now()-interval '1 minute'",
            order["id"])}
        assert actors <= {str(admin)}, actors

        before = await counts(db)
        again = await webhook(api, "orders/paid", order_payload(), "wh-paid-2")
        assert again["action"] == "ORDER_ALREADY_RECORDED" and await counts(db) == before
        print("orders/paid: order, order item, ledger and SOLD link recorded as the system admin; duplicate idempotent")

        # refunds/create reverses exactly what was recorded.
        refunded = await webhook(api, "refunds/create", refund_payload(), "wh-refund-1")
        assert refunded["status"] == "PROCESSED", refunded
        refund = await db.fetchrow("select * from tcg.refund_events where order_item_id=$1", order_item["id"])
        assert refund["amount_minor"] == PRICE_MINOR and refund["owner_id"] == seller and not refund["return_to_stock"]
        ledger = [dict(r) for r in await db.fetch(
            """select entry_type,amount_minor,funds_status from tcg.financial_ledger_entries
               where order_item_id=$1 order by entry_type""", order_item["id"])]
        print("ledger after refund:", [(r["entry_type"], r["amount_minor"], r["funds_status"]) for r in ledger])
        amounts = {}
        for r in ledger:
            amounts[r["entry_type"]] = amounts.get(r["entry_type"], 0) + r["amount_minor"]
        assert amounts["REFUND"] == -PRICE_MINOR
        assert amounts["SALE_REVENUE"] + amounts["REFUND"] == 0
        if "COMMISSION_REVERSAL" in amounts:
            assert amounts["COMMISSION"] + amounts["COMMISSION_REVERSAL"] == 0
        assert all(r["funds_status"] == "PENDING" for r in ledger)
        assert await db.fetchval("select status from tcg.inventory_items where id=$1", item) == "SOLD"

        before = await counts(db)
        await webhook(api, "refunds/create", refund_payload(), "wh-refund-2")
        assert await counts(db) == before
        print("refunds/create: refund event and ledger reversal recorded once; duplicate idempotent")
        print("Shopify order journey PostgreSQL: seller-published card create -> paid -> refund passed")
    finally:
        if api is not None:
            await api.close()
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
