"""Disposable PostgreSQL journey: two owners, identical cards, one pooled Shopify product.

Owner requirement (4 Dec 2026): "we need to be 100% sure that the sale of any
card is going to the right owner that it's allocated to."

Drives the real ``process_shopify_webhook`` on production's order-path schema
(tests/fixtures/shopify_order_schema.sql, with the real commission, refund and
immutability triggers):

* four copies of the same card, two owners, alternating, on ONE pooled
  Shopify variant (``DRP-`` SKU) with allocation priorities 1-4;
* an order for 1, then an order for 2, take the copies strictly in priority
  order (1; then 2 and 3), and every ledger line of each sold unit belongs to
  that copy's owner;
* a part refund of the 2-unit line reverses the first-allocated copy (priority
  2), on its owner only, and never touches another copy;
* an order whose SKU does not match, or that asks for more copies than are
  listed, records nothing and credits nobody;
* the founder reconciliation report lists every sold unit with the right
  owner and no flags.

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

from app import sale_ownership_report, shopify_pipeline
from app.db import _init_connection

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = ROOT / "tests" / "fixtures" / "shopify_order_schema.sql"
FULFILMENTS = ROOT / "database" / "migrations" / "20261129100000_order_item_fulfilments.sql"
ROLES = """
do $$ begin
  if not exists(select 1 from pg_roles where rolname='tcg_api') then create role tcg_api nologin nobypassrls; end if;
  if not exists(select 1 from pg_roles where rolname='anon') then create role anon nologin; end if;
  if not exists(select 1 from pg_roles where rolname='authenticated') then create role authenticated nologin; end if;
end $$;
grant usage on schema tcg to tcg_api;
"""
SHOP = "fqu56y-hm.myshopify.com"
PRICE = 300
PRODUCT, VARIANT, ITEM = 7700001, 7700002, 7700003
SKU = "DRP-OWNERTEST" + uuid4().hex[:7].upper()


def order(n, quantity, *, sku=SKU):
    return {"id": 870000000000000 + n, "name": f"#OWN{n}", "currency": "GBP",
            "created_at": "2026-12-05T10:00:00Z", "processed_at": "2026-12-05T10:00:05Z",
            "source_name": "web", "app_id": 580111,
            "line_items": [{"id": 620000 + n, "variant_id": VARIANT, "product_id": PRODUCT, "sku": sku,
                            "quantity": quantity, "price": "3.00", "total_discount": "0.00"}],
            "shipping_address": {"country_code": "GB"},
            "shipping_lines": [{"title": "Royal Mail Tracked 48", "price": "3.95", "discounted_price": "3.95"}]}


async def main():
    dsn = os.environ["SHOPIFY_ORDER_JOURNEY_TEST_DSN"]
    url = urlsplit(dsn)
    assert url.hostname in {"127.0.0.1", "localhost"} and url.path == "/shopify_order_journey_test"
    db = await asyncpg.connect(dsn)
    try:
        await _init_connection(db)
        if not await db.fetchval("select exists(select 1 from pg_namespace where nspname='tcg')"):
            await db.execute(SCHEMA.read_text(encoding="utf-8"))
        await db.execute(ROLES)
        if not await db.fetchval("select to_regclass('tcg.order_item_fulfilments') is not null"):
            await db.execute(FULFILMENTS.read_text(encoding="utf-8"))

        existing = await db.fetchrow("select user_id from tcg.founder_app_accounts order by founder_slot limit 1")
        if existing:
            admin = existing["user_id"]
        else:
            admin, founder = uuid4(), uuid4()
            await db.execute("insert into auth.users(id,email_confirmed_at) values($1,now())", admin)
            await db.execute("insert into tcg.owners(id,display_name,owner_type,commission_bps,founder_slot) "
                             "values($1,'Founder O','FOUNDER',0,1)", founder)
            await db.execute("insert into tcg.owner_memberships(user_id,owner_id,role) values($1,$2,'PLATFORM_ADMIN')",
                             admin, founder)
            await db.execute("insert into tcg.founder_app_accounts(user_id,owner_id,founder_slot) values($1,$2,1)",
                             admin, founder)
        shopify_pipeline.get_settings = lambda: SimpleNamespace(catalogue_maintenance_actor_user_id=str(admin))

        owners = {}
        for name in ("Owner A", "Owner B"):
            user, owner = uuid4(), uuid4()
            await db.execute("insert into auth.users(id,email_confirmed_at) values($1,now())", user)
            await db.execute("insert into tcg.owners(id,display_name,owner_type,commission_bps) "
                             "values($1,$2,'CONSIGNOR',1000)", owner, name)
            await db.execute("insert into tcg.owner_memberships(user_id,owner_id,role) values($1,$2,'OWNER')",
                             user, owner)
            owners[name] = (owner, user)

        catalogue = await db.fetchval(
            "insert into tcg.catalogue_products(identity_key,product_type,game,name,set_name) "
            "values($1,'CARD','Pokemon','Carvanha','Phantasmal Flames') returning id", f"owner-test:{uuid4()}")
        listing_key = f"shopify-pool:owner-test-{uuid4().hex}"
        copies = []   # (priority, inventory_id, owner_id, code)
        # Linked out of priority order on purpose: priority, not insertion or link time, decides.
        for priority, name in ((3, "Owner A"), (1, "Owner A"), (4, "Owner B"), (2, "Owner B")):
            owner, user = owners[name]
            code = f"INV-OWN-{priority}-{uuid4().hex[:6]}"
            item = await db.fetchval(
                "insert into tcg.inventory_items(inventory_code,catalogue_id,owner_id,status,sale_intent,"
                "store_price_minor,condition,identity_confirmed) "
                "values($1,$2,$3,'APPROVED','FOR_SALE',$4,'Near Mint',true) returning id", code, catalogue, owner, PRICE)
            await db.execute(
                """insert into tcg.shopify_inventory_links(inventory_id,owner_id,created_by_user_id,listing_key,
                     allocation_priority,shop_domain,shopify_product_gid,shopify_variant_gid,shopify_inventory_item_gid,
                     shopify_location_gid,sku,sync_state,test_mode,synced_price_minor)
                   values($1,$2,$3,$4,$5,$6,$7,$8,$9,'gid://shopify/Location/40',$10,'PUBLISHED',false,$11)""",
                item, owner, user, listing_key, priority, SHOP, f"gid://shopify/Product/{PRODUCT}",
                f"gid://shopify/ProductVariant/{VARIANT}", f"gid://shopify/InventoryItem/{ITEM}", SKU, PRICE)
            copies.append((priority, item, owner, code))
        by_priority = {p: (item, owner) for p, item, owner, _ in copies}

        async def webhook(topic, body, webhook_id):
            async with db.transaction():
                return await shopify_pipeline.process_shopify_webhook(db, topic=topic, payload=body,
                                                                      webhook_id=webhook_id)

        async def sold_units(n):
            return await db.fetch(
                """select oi.id, oi.inventory_id, oi.owner_id, soil.allocation_index
                   from tcg.order_items oi join tcg.orders o on o.id=oi.order_id
                   join tcg.shopify_order_item_links soil on soil.order_item_id=oi.id
                   where o.source='SHOPIFY' and o.source_reference=$1 order by soil.allocation_index""",
                str(870000000000000 + n))

        async def ledger_owners(order_item_id):
            return {r["owner_id"] for r in await db.fetch(
                "select owner_id from tcg.financial_ledger_entries where order_item_id=$1", order_item_id)}

        # 1. One unit: the copy with priority 1 (Owner A), whatever the insertion order.
        result = await webhook("orders/paid", order(1, 1), "wh-own-1")
        assert result["action"] == "PAID_ORDER_RECORDED", result
        first = await sold_units(1)
        assert [(r["inventory_id"], r["owner_id"]) for r in first] == [by_priority[1]]
        assert await ledger_owners(first[0]["id"]) == {by_priority[1][1]}
        print("order of 1: priority-1 copy sold, Owner A credited on every ledger line")

        # 2. Two units on one line: priorities 2 (Owner B) and 3 (Owner A), in that order.
        result = await webhook("orders/paid", order(2, 2), "wh-own-2")
        assert result["action"] == "PAID_ORDER_RECORDED", result
        second = await sold_units(2)
        assert [(r["allocation_index"], r["inventory_id"], r["owner_id"]) for r in second] == [
            (1, *by_priority[2]), (2, *by_priority[3])]
        for row in second:
            assert await ledger_owners(row["id"]) == {row["owner_id"]}, row
            assert await db.fetchval("select owner_id from tcg.inventory_items where id=$1",
                                     row["inventory_id"]) == row["owner_id"]
        print("order of 2 across owners: priorities 2 then 3, each ledger line on its own copy's owner")

        # 3. A part refund of that line reverses the first-allocated copy (priority 2, Owner B) only.
        refund = {"id": 9940001, "order_id": 870000000000002, "created_at": "2026-12-06T09:00:00Z",
                  "processed_at": "2026-12-06T09:00:00Z", "note": "One returned",
                  "refund_line_items": [{"line_item_id": 620002, "quantity": 1, "subtotal": "3.00",
                                         "restock_type": "no_restock"}]}
        await webhook("refunds/create", refund, "wh-own-2-refund")
        refunds = await db.fetch(
            """select re.order_item_id, le.owner_id from tcg.refund_events re
               left join tcg.financial_ledger_entries le on le.order_item_id=re.order_item_id
                 and le.entry_type='REFUND'
               where re.order_item_id = any($1::uuid[])""", [r["id"] for r in second])
        assert {r["order_item_id"] for r in refunds} == {second[0]["id"]}, refunds
        assert {r["owner_id"] for r in refunds if r["owner_id"]} <= {by_priority[2][1]}
        assert await ledger_owners(second[1]["id"]) == {by_priority[3][1]}
        print("part refund: priority-2 copy reversed, on Owner B only; the other copy untouched")

        # 4. Nothing is credited when the order does not match what Drop Rate listed.
        for n, body, code in ((3, order(3, 1, sku="DRP-SOMETHING-ELSE"), "SKU_MISMATCH"),
                              (4, order(4, 5), "INSUFFICIENT_LINKED_STOCK")):
            try:
                await webhook("orders/paid", body, f"wh-own-{n}")
            except shopify_pipeline.ShopifyProcessingError as exc:
                assert exc.code == code, exc.code
            else:
                raise AssertionError(f"order {n} should have been refused")
            assert not await db.fetchval("select exists(select 1 from tcg.orders where source_reference=$1)",
                                         str(870000000000000 + n))
        assert await db.fetchval("select status from tcg.inventory_items where id=$1", by_priority[4][0]) == "APPROVED"
        print("SKU mismatch and over-quantity orders: refused, nothing recorded, nobody credited")

        # 5. The founder report: every sold unit on its copy's owner, no flags.
        report = await sale_ownership_report.ownership_report(db, days=3650)
        mine = [u for u in report["units"] if str(u["order_reference"]).startswith("87000000000000")]
        assert len(mine) == 3 and all(not u["flags"] for u in mine), mine
        assert {(u["inventory_code"], str(u["credited_owner_id"])) for u in mine} == {
            (code, str(owner)) for p, _i, owner, code in copies if p in (1, 2, 3)}
        print("founder ownership report: 3 sold units, each on its copy's owner, no flags")
        print("Two owners, identical cards, one pooled product: allocation and ledger ownership passed")
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
