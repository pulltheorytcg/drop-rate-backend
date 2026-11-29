"""Disposable PostgreSQL test: seller funds are released 7 days after delivery (plan 16 WP-C3).

Runs ``funds_release.release_due_funds`` on production's order-path schema
(tests/fixtures/shopify_order_schema.sql, with the real commission, refund and
immutability triggers) plus the real posting migration.

Run in CI by .github/workflows/shopify-order-journey.yml.
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import asyncpg

from app import funds_release
from app.db import _init_connection

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = ROOT / "tests" / "fixtures" / "shopify_order_schema.sql"
MIGRATION = ROOT / "database" / "migrations" / "20261129100000_order_item_fulfilments.sql"
ROLES = """
do $$ begin
  if not exists(select 1 from pg_roles where rolname='tcg_api') then create role tcg_api nologin nobypassrls; end if;
  if not exists(select 1 from pg_roles where rolname='anon') then create role anon nologin; end if;
  if not exists(select 1 from pg_roles where rolname='authenticated') then create role authenticated nologin; end if;
end $$;
"""


async def expect(coro, sqlstate):
    try:
        await coro
    except asyncpg.PostgresError as exc:
        assert exc.sqlstate == sqlstate, (exc.sqlstate, str(exc))
        return
    raise AssertionError(f"expected SQLSTATE {sqlstate}")


async def main():
    dsn = os.environ["SHOPIFY_ORDER_JOURNEY_TEST_DSN"]
    url = urlsplit(dsn)
    assert url.hostname in {"127.0.0.1", "localhost"} and url.path == "/shopify_order_journey_test"
    db = await asyncpg.connect(dsn)
    pool = await asyncpg.create_pool(dsn, min_size=1, max_size=4, init=_init_connection)
    try:
        await _init_connection(db)
        if not await db.fetchval("select exists(select 1 from pg_namespace where nspname='tcg')"):
            await db.execute(SCHEMA.read_text(encoding="utf-8"))
        await db.execute(ROLES)
        if not await db.fetchval("select to_regclass('tcg.order_item_fulfilments') is not null"):
            await db.execute(MIGRATION.read_text(encoding="utf-8"))

        seller_user, seller = uuid4(), uuid4()
        await db.execute("insert into auth.users(id,email_confirmed_at) values($1,now())", seller_user)
        # Founder slots are 1-3 and earlier steps in this database may have used them all:
        # reuse an existing founder admin when there is one.
        existing = await db.fetchrow("select user_id,owner_id from tcg.founder_app_accounts order by founder_slot limit 1")
        if existing:
            admin, founder = existing["user_id"], existing["owner_id"]
        else:
            admin, founder = uuid4(), uuid4()
            await db.execute("insert into auth.users(id,email_confirmed_at) values($1,now())", admin)
            await db.execute("insert into tcg.owners(id,display_name,owner_type,commission_bps,founder_slot) "
                             "values($1,'Founder R','FOUNDER',0,1)", founder)
            await db.execute("insert into tcg.owner_memberships(user_id,owner_id,role) values($1,$2,'PLATFORM_ADMIN')",
                             admin, founder)
            await db.execute("insert into tcg.founder_app_accounts(user_id,owner_id,founder_slot) values($1,$2,1)",
                             admin, founder)
        await db.execute("insert into tcg.owners(id,display_name,owner_type,commission_bps) "
                         "values($1,'Seller R','CONSIGNOR',1000)", seller)
        await db.execute("insert into tcg.owner_memberships(user_id,owner_id,role) values($1,$2,'OWNER')",
                         seller_user, seller)
        await db.execute("select set_config('tcg.user_id',$1,false)", str(admin))  # delivery needs an admin

        async def confirmed(order, item):
            await db.execute("insert into tcg.order_item_reconciliations(order_item_id,order_id,owner_id,"
                             "fees_reconciled_at,fees_source,shipping_cost_reconciled_at,shipping_cost_source) "
                             "values($1,$2,$3,now(),'TEST',now(),'TEST')", item, order, seller)

        async def sold(delivered_days_ago, *, refund_minor=0, order_status="PAID", reconciled=True):
            order = await db.fetchval("insert into tcg.orders(source,source_reference,status) "
                                      "values('SHOPIFY',$1,$2) returning id", str(uuid4().int)[:15], order_status)
            item = await db.fetchval("insert into tcg.order_items(order_id,inventory_id,owner_id,sale_price_minor,sold_at) "
                                     "values($1,$2,$3,450,now()-interval '20 days') returning id", order, uuid4(), seller)
            await db.execute("insert into tcg.financial_ledger_entries(owner_id,order_id,order_item_id,entry_type,"
                             "amount_minor,funds_status,source_key) values($1,$2,$3,'SALE_REVENUE',450,'PENDING',$4)",
                             seller, order, item, f"sale:{item}")
            if refund_minor:
                await db.execute("insert into tcg.financial_ledger_entries(owner_id,order_id,order_item_id,entry_type,"
                                 "amount_minor,funds_status,source_key) values($1,$2,$3,'REFUND',$4,'PENDING',$5)",
                                 seller, order, item, -refund_minor, f"refund:{item}")
            posted = f"now()-interval '{delivered_days_ago + 2} days'"
            await db.execute(
                f"""insert into tcg.order_item_fulfilments(order_item_id,owner_id,who_posted,posted_at,delivered_at,
                      delivered_source,created_by_user_id)
                    values($1,$2,'SELF',{posted},now()-make_interval(days => $3),'CARRIER',$4)""",
                item, seller, delivered_days_ago, admin)
            if reconciled:
                await confirmed(order, item)
            return item

        async def by_status(item):
            rows = await db.fetch("select funds_status,sum(amount_minor)::bigint s from tcg.financial_ledger_entries "
                                  "where order_item_id=$1 group by 1", item)
            return {r["funds_status"]: r["s"] for r in rows}

        full = await sold(8)
        early = await sold(6)
        partial = await sold(10, refund_minor=150, order_status="PARTIALLY_REFUNDED")
        refunded = await sold(9, refund_minor=450, order_status="REFUNDED")
        zero = await sold(9, refund_minor=450)  # still PAID but nothing left pending
        unconfirmed = await sold(9, reconciled=False)  # fees / postage not yet confirmed

        counts = await funds_release.release_due_funds(pool, admin)
        assert counts["released"] == 2 and counts["nothing_pending"] == 1 and counts["failed"] == 0, counts
        assert await by_status(full) == {"PENDING": 0, "AVAILABLE": 405}          # 450 sale - 45 commission
        assert await by_status(partial) == {"PENDING": 0, "AVAILABLE": 270}       # 450-45-150+15
        assert "AVAILABLE" not in await by_status(early)                          # only 6 days
        assert "AVAILABLE" not in await by_status(refunded)                       # refunded order excluded
        assert "AVAILABLE" not in await by_status(zero)                           # nothing left to release
        assert "AVAILABLE" not in await by_status(unconfirmed)                    # waits for fees + postage
        rows = await db.fetch("select entry_type,funds_status,amount_minor,source_key from tcg.financial_ledger_entries "
                              "where order_item_id=$1 and source_key like 'release:%' order by amount_minor", full)
        assert [(r["entry_type"], r["funds_status"], r["amount_minor"]) for r in rows] == [
            ("ADJUSTMENT", "PENDING", -405), ("ADJUSTMENT", "AVAILABLE", 405)]
        assert [r["source_key"] for r in rows] == list(funds_release.release_keys(full))
        print("release after 7 days: full 405, partial refund 270, early / refunded / nothing-left untouched")

        # Drop Rate pays postage: confirmed as nil once; fees still unconfirmed, so no release yet.
        from app import sale_reconciliation
        from app.db import user_connection
        pending_item = {"order_item_id": unconfirmed, "owner_id": seller,
                        "order_id": await db.fetchval("select order_id from tcg.order_items where id=$1", unconfirmed)}
        async with user_connection(pool, admin, "postage-test") as connection:
            assert await sale_reconciliation.confirm_postage(connection, pending_item) is True
            assert await sale_reconciliation.confirm_postage(connection, pending_item) is False
        rec = await db.fetchrow("select fees_reconciled_at,shipping_cost_source from tcg.order_item_reconciliations "
                                "where order_item_id=$1", unconfirmed)
        assert rec["fees_reconciled_at"] is None and rec["shipping_cost_source"] == "DROP_RATE_PAYS_POSTAGE"
        await funds_release.release_due_funds(pool, admin)
        assert "AVAILABLE" not in await by_status(unconfirmed)
        print("postage confirmed as Drop Rate's cost once; release still waits for Shopify's fees")

        # Running again releases nothing twice.
        again = await funds_release.release_due_funds(pool, admin)
        assert again["released"] == 0, again
        assert await by_status(full) == {"PENDING": 0, "AVAILABLE": 405}

        # Two runs racing on a newly due card: exactly one release.
        race = await sold(8)
        results = await asyncio.gather(funds_release.release_due_funds(pool, admin),
                                       funds_release.release_due_funds(pool, admin))
        assert sum(r["released"] for r in results) == 1, results
        assert await by_status(race) == {"PENDING": 0, "AVAILABLE": 405}
        assert await db.fetchval("select count(*) from tcg.financial_ledger_entries "
                                 "where order_item_id=$1 and source_key like 'release:%'", race) == 2
        print("idempotent: rerun and two racing runs release once")

        # Release rows are as immutable as every other ledger row.
        await expect(db.execute("update tcg.financial_ledger_entries set amount_minor=1 where source_key=$1",
                                funds_release.release_keys(full)[1]), "55000")
        # A non-admin cannot run the release.
        try:
            await funds_release.release_due_funds(pool, seller_user)
        except Exception as exc:  # require_platform_admin raises
            assert "admin" in str(exc).lower() or getattr(exc, "status_code", None) == 403, exc
        else:
            raise AssertionError("a seller must not be able to release funds")
        # C5: a refund after release comes off AVAILABLE; if the seller was already paid,
        # the balance goes negative and the founder is alerted.
        from types import SimpleNamespace

        from app import shopify_pipeline
        shopify_pipeline.get_settings = lambda: SimpleNamespace(catalogue_maintenance_actor_user_id=str(admin))
        catalogue = await db.fetchval("insert into tcg.catalogue_products(identity_key,product_type,game,name,set_name) "
                                      "values($1,'CARD','Pokemon','Eevee','Jungle') returning id", f"release:{uuid4()}")
        code = f"INV-REL-{uuid4().hex[:6]}"
        inventory = await db.fetchval(
            "insert into tcg.inventory_items(inventory_code,catalogue_id,owner_id,status,sale_intent,store_price_minor,"
            "condition) values($1,$2,$3,'SOLD','FOR_SALE',450,'Near Mint') returning id", code, catalogue, seller)
        variant = "gid://shopify/ProductVariant/8800001"
        await db.execute(
            """insert into tcg.shopify_inventory_links(inventory_id,owner_id,created_by_user_id,listing_key,
                 allocation_priority,shop_domain,shopify_product_gid,shopify_variant_gid,shopify_inventory_item_gid,
                 shopify_location_gid,sku,sync_state,test_mode,synced_price_minor)
               values($1,$2,$3,$4,1,'fqu56y-hm.myshopify.com','gid://shopify/Product/8800000',$5,
                 'gid://shopify/InventoryItem/8800002','gid://shopify/Location/40',$6,'SOLD',false,450)""",
            inventory, seller, seller_user, f"inventory:{inventory}", variant, code)
        order_ref = "880000000000001"
        order = await db.fetchval("insert into tcg.orders(source,source_reference,status) values('SHOPIFY',$1,'PAID') "
                                  "returning id", order_ref)
        paid_item = await db.fetchval(
            "insert into tcg.order_items(order_id,inventory_id,owner_id,sale_price_minor,sold_at) "
            "values($1,$2,$3,450,now()-interval '20 days') returning id", order, inventory, seller)
        await db.execute(
            "insert into tcg.shopify_order_item_links(order_item_id,owner_id,created_by_user_id,shopify_order_id,"
            "shopify_line_item_id,shopify_variant_gid,allocation_index) values($1,$2,$3,$4,'88001',$5,1)",
            paid_item, seller, seller_user, order_ref, variant)
        await db.execute("insert into tcg.financial_ledger_entries(owner_id,order_id,order_item_id,entry_type,"
                         "amount_minor,funds_status,source_key) values($1,$2,$3,'SALE_REVENUE',450,'PENDING',$4)",
                         seller, order, paid_item, f"sale:{paid_item}")
        await db.execute(
            """insert into tcg.order_item_fulfilments(order_item_id,owner_id,who_posted,posted_at,delivered_at,
                 delivered_source,created_by_user_id)
               values($1,$2,'SELF',now()-interval '12 days',now()-interval '10 days','CARRIER',$3)""",
            paid_item, seller, admin)
        await confirmed(order, paid_item)
        assert (await funds_release.release_due_funds(pool, admin))["released"] == 1
        assert await by_status(paid_item) == {"PENDING": 0, "AVAILABLE": 405}
        # The seller withdraws everything they have available (all of it, across this seller).
        seller_available = await db.fetchval("select sum(amount_minor) from tcg.financial_ledger_entries "
                                             "where owner_id=$1 and funds_status='AVAILABLE'", seller)
        await db.execute("insert into tcg.financial_ledger_entries(owner_id,entry_type,amount_minor,funds_status,"
                         "source_key) values($1,'PAYOUT',$2,'AVAILABLE',$3)", seller, -seller_available,
                         f"payout:test:{uuid4()}")
        refund = {"id": 9910001, "order_id": int(order_ref), "created_at": "2026-12-20T09:00:00Z",
                  "processed_at": "2026-12-20T09:00:00Z", "note": "Late return",
                  "refund_line_items": [{"line_item_id": 88001, "quantity": 1, "subtotal": "4.50",
                                         "restock_type": "no_restock"}]}
        async with db.transaction():
            result = await shopify_pipeline.process_shopify_webhook(
                db, topic="refunds/create", payload=refund, webhook_id="wh-c5-refund")
        assert result["status"] == "PROCESSED", result
        rows = {r["entry_type"]: (r["funds_status"], r["amount_minor"]) for r in await db.fetch(
            "select entry_type,funds_status,amount_minor from tcg.financial_ledger_entries "
            "where order_item_id=$1 and entry_type in ('REFUND','COMMISSION_REVERSAL')", paid_item)}
        assert rows == {"REFUND": ("AVAILABLE", -450), "COMMISSION_REVERSAL": ("AVAILABLE", 45)}, rows
        assert await by_status(paid_item) == {"PENDING": 0, "AVAILABLE": 0}  # 405 - 450 + 45
        owed = await db.fetchval("select sum(amount_minor) from tcg.financial_ledger_entries "
                                 "where owner_id=$1 and funds_status='AVAILABLE'", seller)
        assert owed == -405, owed
        alert = await db.fetchrow("select owner_id,severity,metadata from tcg.action_required_items "
                                  "where code='SELLER_BALANCE_NEGATIVE'")
        assert alert and alert["owner_id"] == founder and alert["severity"] == "HIGH", alert
        assert alert["metadata"]["available_minor"] == -405 and alert["metadata"]["refund_minor"] == 450
        # Nothing left to release for that card.
        assert (await funds_release.release_due_funds(pool, admin))["released"] == 0
        print("C5 refund after release and payout: taken from AVAILABLE, seller owes 4.05, founder alerted")

        print("Funds release PostgreSQL: 7-day release, refunds, idempotency, race, immutability, admin-only passed")
    finally:
        await pool.close()
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
