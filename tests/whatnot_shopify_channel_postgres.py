"""Disposable PostgreSQL journey: Whatnot sales arriving through Whatnot's Shopify app.

Drives the real ``process_shopify_webhook``, ``sale_reconciliation``,
``funds_release`` and the founder routes of ``whatnot_shopify_channel`` on
production's order-path schema (tests/fixtures/shopify_order_schema.sql, with
the real commission, refund and immutability triggers) plus the real
migrations:

* an ordinary Shopify order is recorded exactly as before (sales channel
  empty, Shopify fee import still asked) and its origin is stored and logged;
* an order from an identifier that is not in the table is logged and treated
  as Shopify; adding the identifier marks earlier untouched orders as Whatnot
  and lists one whose fees were already confirmed;
* a Whatnot order records WHATNOT, skips the Shopify fee import and holds its
  money until a founder records Whatnot's fee once (duplicates refused, two
  racing entries write one row), then releases normally;
* a full refund gives the recorded fee back once; a part refund keeps it; a
  cancelled pending Whatnot order releases its card;
* sellers cannot add identifiers or record fees.

Run in CI by .github/workflows/shopify-order-journey.yml.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import asyncpg
from fastapi import HTTPException

from app import finance, funds_release, sale_reconciliation, shopify_pipeline
from app import whatnot_shopify_channel as channel
from app.db import _init_connection

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = ROOT / "tests" / "fixtures" / "shopify_order_schema.sql"
FULFILMENTS = ROOT / "database" / "migrations" / "20261129100000_order_item_fulfilments.sql"
MIGRATION = ROOT / "database" / "migrations" / "20261204170000_whatnot_shopify_sales_channel.sql"
ROLES = """
do $$ begin
  if not exists(select 1 from pg_roles where rolname='tcg_api') then create role tcg_api nologin nobypassrls; end if;
  if not exists(select 1 from pg_roles where rolname='anon') then create role anon nologin; end if;
  if not exists(select 1 from pg_roles where rolname='authenticated') then create role authenticated nologin; end if;
end $$;
grant usage on schema tcg to tcg_api;
"""
SHOP = "fqu56y-hm.myshopify.com"
WHATNOT_APP_ID = 4242424242  # a test value: Whatnot's real app id is read off its first order
PRICE = 450


class Logs(logging.Handler):
    def __init__(self):
        super().__init__(logging.INFO)
        self.lines: list[str] = []

    def emit(self, record):
        self.lines.append(record.getMessage())


def payload(n: int, *, app_id=None, source_name="web", price="4.50"):
    out = {
        "id": 830000000000000 + n, "name": f"#WN{n}", "currency": "GBP",
        "created_at": "2026-12-04T10:00:00Z", "processed_at": "2026-12-04T10:00:05Z",
        "line_items": [{"id": 610000 + n, "variant_id": 6100002 + 10 * n, "product_id": 6100001 + 10 * n,
                        "quantity": 1, "price": price, "total_discount": "0.00"}],
        "shipping_address": {"country_code": "GB"},
        "shipping_lines": [{"title": "Royal Mail Tracked 48", "price": "3.95", "discounted_price": "3.95"}],
    }
    if app_id is not None:
        out["app_id"] = app_id
    if source_name is not None:
        out["source_name"] = source_name
    return out


def refund(n: int, refund_id: int, subtotal="4.50"):
    return {"id": refund_id, "order_id": 830000000000000 + n, "created_at": "2026-12-05T09:00:00Z",
            "processed_at": "2026-12-05T09:00:00Z", "note": "Buyer returned it",
            "refund_line_items": [{"line_item_id": 610000 + n, "quantity": 1, "subtotal": subtotal,
                                   "restock_type": "no_restock"}]}


async def expect_http(coro, status):
    try:
        await coro
    except HTTPException as exc:
        assert exc.status_code == status, (exc.status_code, exc.detail)
        return exc
    raise AssertionError(f"expected HTTP {status}")


async def main():
    dsn = os.environ["SHOPIFY_ORDER_JOURNEY_TEST_DSN"]
    url = urlsplit(dsn)
    assert url.hostname in {"127.0.0.1", "localhost"} and url.path == "/shopify_order_journey_test"
    db = await asyncpg.connect(dsn)
    pool = await asyncpg.create_pool(dsn, min_size=1, max_size=4, init=_init_connection)
    logs = Logs()
    logging.getLogger(channel.__name__).addHandler(logs)
    logging.getLogger(channel.__name__).setLevel(logging.INFO)
    try:
        await _init_connection(db)
        if not await db.fetchval("select exists(select 1 from pg_namespace where nspname='tcg')"):
            await db.execute(SCHEMA.read_text(encoding="utf-8"))
        await db.execute(ROLES)
        if not await db.fetchval("select to_regclass('tcg.order_item_fulfilments') is not null"):
            await db.execute(FULFILMENTS.read_text(encoding="utf-8"))
        await db.execute(MIGRATION.read_text(encoding="utf-8"))
        await db.execute(MIGRATION.read_text(encoding="utf-8"))  # safe to apply twice

        # Accounts: reuse the founder admin of earlier steps in this database when there is one.
        existing = await db.fetchrow("select user_id,owner_id from tcg.founder_app_accounts order by founder_slot limit 1")
        if existing:
            admin, founder = existing["user_id"], existing["owner_id"]
        else:
            admin, founder = uuid4(), uuid4()
            await db.execute("insert into auth.users(id,email_confirmed_at) values($1,now())", admin)
            await db.execute("insert into tcg.owners(id,display_name,owner_type,commission_bps,founder_slot) "
                             "values($1,'Founder W','FOUNDER',0,1)", founder)
            await db.execute("insert into tcg.owner_memberships(user_id,owner_id,role) values($1,$2,'PLATFORM_ADMIN')",
                             admin, founder)
            await db.execute("insert into tcg.founder_app_accounts(user_id,owner_id,founder_slot) values($1,$2,1)",
                             admin, founder)
        seller_user, seller = uuid4(), uuid4()
        await db.execute("insert into auth.users(id,email_confirmed_at) values($1,now())", seller_user)
        await db.execute("insert into tcg.owners(id,display_name,owner_type,commission_bps) "
                         "values($1,'Seller W','CONSIGNOR',1000)", seller)
        await db.execute("insert into tcg.owner_memberships(user_id,owner_id,role) values($1,$2,'OWNER')",
                         seller_user, seller)
        shopify_pipeline.get_settings = lambda: SimpleNamespace(catalogue_maintenance_actor_user_id=str(admin))
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=pool)),
                                  state=SimpleNamespace(request_id="whatnot-shopify-test"))
        as_admin, as_seller = SimpleNamespace(user_id=admin), SimpleNamespace(user_id=seller_user)

        async def listed(n):
            catalogue = await db.fetchval(
                "insert into tcg.catalogue_products(identity_key,product_type,game,name,set_name) "
                "values($1,'CARD','Pokemon','Snorlax','Jungle') returning id", f"whatnot-shopify:{n}:{uuid4()}")
            code = f"INV-WN-{n}-{uuid4().hex[:4]}"
            item = await db.fetchval(
                "insert into tcg.inventory_items(inventory_code,catalogue_id,owner_id,status,sale_intent,"
                "store_price_minor,condition,identity_confirmed) "
                "values($1,$2,$3,'APPROVED','FOR_SALE',$4,'Near Mint',true) returning id", code, catalogue, seller, PRICE)
            await db.execute(
                """insert into tcg.shopify_inventory_links(inventory_id,owner_id,created_by_user_id,listing_key,
                     allocation_priority,shop_domain,shopify_product_gid,shopify_variant_gid,shopify_inventory_item_gid,
                     shopify_location_gid,sku,sync_state,test_mode,synced_price_minor)
                   values($1,$2,$3,$4,1,$5,$6,$7,$8,'gid://shopify/Location/40',$9,'PUBLISHED',false,$10)""",
                item, seller, seller_user, f"inventory:{item}", SHOP,
                f"gid://shopify/Product/{6100001 + 10 * n}", f"gid://shopify/ProductVariant/{6100002 + 10 * n}",
                f"gid://shopify/InventoryItem/{6100003 + 10 * n}", code, PRICE)
            return item

        async def webhook(topic, body, webhook_id):
            async with db.transaction():
                return await shopify_pipeline.process_shopify_webhook(db, topic=topic, payload=body,
                                                                      webhook_id=webhook_id)

        async def sold(n, **kwargs):
            await listed(n)
            result = await webhook("orders/paid", payload(n, **kwargs), f"wh-wn-{n}-paid")
            assert result["action"] == "PAID_ORDER_RECORDED", result
            order = await db.fetchrow("select * from tcg.orders where source='SHOPIFY' and source_reference=$1",
                                      str(830000000000000 + n))
            item = await db.fetchval("select id from tcg.order_items where order_id=$1", order["id"])
            return order, item

        async def delivered(item, days=8):
            # Only Drop Rate records delivery: act as the founder admin for this one write.
            await db.execute("select set_config('tcg.user_id',$1,false)", str(admin))
            await db.execute(
                """insert into tcg.order_item_fulfilments(order_item_id,owner_id,who_posted,posted_at,delivered_at,
                     delivered_source,created_by_user_id)
                   values($1,$2,'SELF',now()-make_interval(days => $3+2),now()-make_interval(days => $3),'CARRIER',$4)""",
                item, seller, days, admin)
            await db.execute("select set_config('tcg.user_id','',false)")

        async def ledger(item):
            return {r["entry_type"]: r["total"] for r in await db.fetch(
                "select entry_type,sum(amount_minor)::bigint total from tcg.financial_ledger_entries "
                "where order_item_id=$1 group by 1", item)}

        async def by_status(item):
            return {r["funds_status"]: r["s"] for r in await db.fetch(
                "select funds_status,sum(amount_minor)::bigint s from tcg.financial_ledger_entries "
                "where order_item_id=$1 group by 1", item)}

        def fee(item, minor, note="Whatnot earnings statement, order 12345", user=as_admin):
            return channel.post_fee(item, channel.FeeRequest(fee_minor=minor, source_note=note), request, user)

        # 1. An ordinary Shopify order: recorded exactly as before, its origin kept and logged.
        plain, plain_item = await sold(1, app_id=580111, source_name="web")
        assert plain["sales_channel"] is None
        assert (plain["origin_source_name"], plain["origin_app_id"]) == ("web", "580111")
        assert await ledger(plain_item) == {"SALE_REVENUE": PRICE, "COMMISSION": -45}
        assert any("SHOPIFY_ORDER_ORIGIN" in line and "'web'" in line and "app_id=580111" in line
                   and "channel=SHOPIFY recognised=no" in line for line in logs.lines), logs.lines
        print("ordinary Shopify order: recorded as before, origin web / 580111 stored and logged")

        # 2. Unusable origin data is stored as nothing and the order is ordinary.
        odd, _ = await sold(2, app_id="not-a-number", source_name="x" * 300)
        assert (odd["sales_channel"], odd["origin_source_name"], odd["origin_app_id"]) == (None, None, None)
        print("invalid source_name / app_id: stored as nothing, ordinary Shopify order")

        # 3. Whatnot's app before its identifier is known: logged and treated as Shopify.
        early, early_item = await sold(3, app_id=WHATNOT_APP_ID, source_name="whatnot-app-test")
        assert early["sales_channel"] is None
        assert any(f"app_id={WHATNOT_APP_ID}" in line and "recognised=no" in line for line in logs.lines)
        touched, touched_item = await sold(4, app_id=WHATNOT_APP_ID, source_name="whatnot-app-test")
        await db.execute("insert into tcg.order_item_reconciliations(order_item_id,order_id,owner_id,fees_reconciled_at,"
                         "fees_source) values($1,$2,$3,now(),'SHOPIFY_ORDER_TRANSACTIONS')",
                         touched_item, touched["id"], seller)
        for held in (early, touched):
            status = await db.fetchval("select status from tcg.action_required_items where dedupe_key=$1",
                                       f"shopify_order_origin_unknown:{held['source_reference']}")
            assert status == "OPEN", (held["source_reference"], status)
        assert any(f"SHOPIFY_ORDER_ORIGIN_HELD" in line and f"app_id={WHATNOT_APP_ID}" in line
                   for line in logs.lines), logs.lines
        print("unknown origin: logged with its app id at warning, recorded as a Shopify order, money held")

        # 4. Adding the identifier is founder-only, audited, idempotent; it marks earlier untouched orders.
        body = channel.IdentifierRequest(field="app_id", value=str(WHATNOT_APP_ID),
                                         note="Read off Whatnot order #WN3 on 4 Dec")
        await expect_http(channel.post_identifier(body, request, as_seller), 403)
        await expect_http(channel.post_identifier(
            channel.IdentifierRequest(field="app_id", value="12ab", note="typo"), request, as_admin), 422)
        added = await channel.post_identifier(body, request, as_admin)
        assert added["status"] == "ADDED", added
        assert added["orders_marked_whatnot"] == [str(early["id"])], added
        assert added["orders_need_review"] == [str(touched["id"])], added
        assert await db.fetchval("select sales_channel from tcg.orders where id=$1", early["id"]) == "WHATNOT"
        assert await db.fetchval("select sales_channel from tcg.orders where id=$1", touched["id"]) is None
        assert await db.fetchval("select status from tcg.action_required_items where dedupe_key=$1",
                                 f"shopify_order_origin_unknown:{early['source_reference']}") == "RESOLVED"
        assert await db.fetchval("select status from tcg.action_required_items where dedupe_key=$1",
                                 f"shopify_order_origin_unknown:{touched['source_reference']}") == "OPEN"
        await expect_http(channel.post_identifier(channel.IdentifierRequest(
            field="app_id", value=channel.ONLINE_STORE_APP_ID, note="wrong"), request, as_admin), 422)
        await expect_http(channel.post_identifier(channel.IdentifierRequest(
            field="app_id", value="341262598145", note="wrong"), request, as_admin), 422)
        again = await channel.post_identifier(body, request, as_admin)
        assert again["status"] == "ALREADY_ADDED" and again["orders_marked_whatnot"] == [], again
        assert await db.fetchval("select count(*) from tcg.sales_channel_identifiers") == 1
        audit = await db.fetchrow("select actor,new_values from tcg.audit_events "
                                  "where action='SALES_CHANNEL_IDENTIFIER_ADDED'")
        assert audit["actor"] == str(admin) and audit["new_values"]["value"] == str(WHATNOT_APP_ID), audit
        # The row-level rule holds for the app role too, not only the route check.
        try:
            async with db.transaction():
                await db.execute("select set_config('tcg.user_id',$1,true)", str(seller_user))
                await db.execute("set local role tcg_api")
                await db.execute("insert into tcg.sales_channel_identifiers(field,value,channel,note) "
                                 "values('source_name','sneaky','WHATNOT','seller')")
        except asyncpg.InsufficientPrivilegeError:
            pass
        else:
            raise AssertionError("a seller must not add a sales channel identifier")
        assert await db.fetchval("select current_user") == "postgres"
        listed_ids = await channel.list_identifiers(request, as_admin)
        assert [r["value"] for r in listed_ids["identifiers"]] == [str(WHATNOT_APP_ID)]
        origins = await channel.recent_origins(request, as_admin, limit=200)
        assert any(o["origin_app_id"] == str(WHATNOT_APP_ID) for o in origins["orders"])
        print("identifier: founder-only (route and row rule), audited, idempotent; 1 earlier order marked, 1 listed")

        # 5. A Whatnot order from now on: WHATNOT, Shopify fee import skipped, money held.
        sale, sale_item = await sold(5, app_id=WHATNOT_APP_ID, source_name="whatnot-app-test")
        assert sale["sales_channel"] == "WHATNOT" and sale["source"] == "SHOPIFY"
        assert await ledger(sale_item) == {"SALE_REVENUE": PRICE, "COMMISSION": -45}
        assert any(f"app_id={WHATNOT_APP_ID} channel=WHATNOT recognised=yes" in line for line in logs.lines)
        await delivered(sale_item)
        await delivered(plain_item)
        asked = []

        async def shopify_fee_import(**kwargs):
            asked.append(kwargs["order_id"])
            return {"fees_complete": False}

        real_import = sale_reconciliation._reconcile_shopify_fees_once
        sale_reconciliation._reconcile_shopify_fees_once = shopify_fee_import
        try:
            await sale_reconciliation.reconcile_sales(pool, admin, limit=500)
        finally:
            sale_reconciliation._reconcile_shopify_fees_once = real_import
        assert plain["id"] in asked, "an ordinary Shopify sale still asks Shopify for its fees"
        assert sale["id"] not in asked, "a Whatnot sale never takes its fee from Shopify"
        rec = await db.fetchrow("select fees_reconciled_at,shipping_cost_source from tcg.order_item_reconciliations "
                                "where order_item_id=$1", sale_item)
        assert rec["fees_reconciled_at"] is None and rec["shipping_cost_source"] == "DROP_RATE_PAYS_POSTAGE"

        def no_shopify():
            raise AssertionError("Shopify must not be called for a Whatnot sale")

        real_client = finance._shopify_client
        finance._shopify_client = no_shopify
        try:
            await expect_http(finance._reconcile_shopify_fees_once(
                pool=pool, user_id=admin, request_id="t", order_id=sale["id"], owner_id=seller), 409)
        finally:
            finance._shopify_client = real_client
        await funds_release.release_due_funds(pool, admin, limit=500)
        assert "AVAILABLE" not in await by_status(sale_item), "held until Whatnot's fee is recorded"
        print("Whatnot order: WHATNOT recorded, Shopify fee import skipped and refused, money held")

        # 6. Recording the fee: founder-only, checked, once.
        await expect_http(fee(sale_item, 50, user=as_seller), 403)
        await expect_http(fee(plain_item, 50), 422)
        await expect_http(fee(sale_item, PRICE), 422)
        await expect_http(fee(uuid4(), 50), 404)
        recorded = await fee(sale_item, 50)
        assert recorded["status"] == "RECORDED", recorded
        assert (await fee(sale_item, 50))["status"] == "ALREADY_RECORDED"
        await expect_http(fee(sale_item, 60), 409)
        rows = await db.fetch("select amount_minor,source_key,funds_status from tcg.financial_ledger_entries "
                              "where order_item_id=$1 and entry_type='PLATFORM_FEE'", sale_item)
        assert [(r["amount_minor"], r["source_key"], r["funds_status"]) for r in rows] == [
            (-50, channel.fee_key(sale_item), "PENDING")]
        rec = await db.fetchrow("select fees_source from tcg.order_item_reconciliations where order_item_id=$1",
                                sale_item)
        assert rec["fees_source"] == "FOUNDER_WHATNOT_FEE:50"
        assert await db.fetchval("select actor from tcg.audit_events where entity_type='financial_ledger_entries' "
                                 "and new_values->>'source_key'=$1", channel.fee_key(sale_item)) == str(admin)
        await funds_release.release_due_funds(pool, admin, limit=500)
        assert await by_status(sale_item) == {"PENDING": 0, "AVAILABLE": PRICE - 45 - 50}
        # A Shopify fee import after the fee cannot overwrite it.
        await expect_http(finance._reconcile_shopify_fees_once(
            pool=pool, user_id=admin, request_id="t", order_id=sale["id"], owner_id=seller), 409)
        print("fee recorded once (403 seller, 422 not Whatnot / too big, 409 different amount); then released 3.55")

        # 7. Two founders entering the same fee at once: one row.
        race, race_item = await sold(6, app_id=WHATNOT_APP_ID)
        results = await asyncio.gather(fee(race_item, 40), fee(race_item, 40))
        assert sorted(r["status"] for r in results) == ["ALREADY_RECORDED", "RECORDED"], results
        assert await db.fetchval("select count(*) from tcg.financial_ledger_entries where order_item_id=$1 "
                                 "and entry_type='PLATFORM_FEE'", race_item) == 1
        print("two racing fee entries: one row")

        # 8. Full refund after the fee: the fee is given back once; everything nets to zero.
        back, back_item = await sold(7, app_id=WHATNOT_APP_ID)
        assert (await fee(back_item, 50))["status"] == "RECORDED"
        refunded = await webhook("refunds/create", refund(7, 9930007), "wh-wn-7-refund")
        assert refunded["action"] == "REFUND_RECORDED", refunded
        assert refunded["whatnot_fees_reversed"] == [
            {"order_item_id": str(back_item), "reversed_minor": 50, "funds_status": "PENDING"}], refunded
        assert await ledger(back_item) == {"SALE_REVENUE": PRICE, "COMMISSION": -45, "PLATFORM_FEE": 0,
                                           "REFUND": -PRICE, "COMMISSION_REVERSAL": 45}
        assert await db.fetchval("select status from tcg.orders where id=$1", back["id"]) == "REFUNDED"
        try:
            await webhook("refunds/create", refund(7, 9930007), "wh-wn-7-refund-2")
        except shopify_pipeline.ShopifyProcessingError as exc:
            assert exc.code == "REFUND_ALLOCATION_MISMATCH", exc.code
        assert await db.fetchval("select count(*) from tcg.financial_ledger_entries where source_key=$1",
                                 channel.fee_reversal_key(back_item)) == 1
        print("full refund: sale, commission and Whatnot fee all reversed once; net 0")

        # 9. Refunded before any fee: nothing to give back, and no fee can be entered.
        undone, undone_item = await sold(8, app_id=WHATNOT_APP_ID)
        refunded = await webhook("refunds/create", refund(8, 9930008), "wh-wn-8-refund")
        assert "whatnot_fees_reversed" not in refunded, refunded
        await expect_http(fee(undone_item, 50), 409)
        assert sum((await ledger(undone_item)).values()) == 0
        print("refunded before the fee: nothing reversed, fee entry refused")

        # 10. Part refund keeps the fee.
        part, part_item = await sold(9, app_id=WHATNOT_APP_ID)
        assert (await fee(part_item, 50))["status"] == "RECORDED"
        refunded = await webhook("refunds/create", refund(9, 9930009, subtotal="1.50"), "wh-wn-9-refund")
        assert "whatnot_fees_reversed" not in refunded, refunded
        assert (await ledger(part_item))["PLATFORM_FEE"] == -50
        print("part refund: Whatnot fee kept")

        # 11. An ordinary Shopify refund is unchanged (no Whatnot keys, no fee rows).
        plain_refund = await webhook("refunds/create", refund(1, 9930001), "wh-wn-1-refund")
        assert set(plain_refund) == {"status", "action", "items", "shipping_refund_minor", "shipping_allocations"}
        assert "PLATFORM_FEE" not in await ledger(plain_item)
        print("ordinary Shopify refund: same result shape and rows as before")

        # 12. A pending Whatnot order cancelled before payment: the card is back on sale.
        card = await listed(10)
        created = await webhook("orders/create", payload(10, app_id=WHATNOT_APP_ID), "wh-wn-10-create")
        assert created["action"] == "PENDING_ORDER_RESERVED", created
        cancelled = await webhook("orders/cancelled", payload(10, app_id=WHATNOT_APP_ID), "wh-wn-10-cancel")
        assert cancelled["action"] == "PENDING_ORDER_RELEASED", cancelled
        assert await db.fetchval("select status from tcg.inventory_items where id=$1", card) == "APPROVED"
        assert not await db.fetchval("select exists(select 1 from tcg.orders where source_reference=$1)",
                                     str(830000000000010))
        print("cancelled pending Whatnot order: reservation released, no money rows")

        # 13. A test-app order and an unknown-app order: recorded (card sold), money held until checked.
        def hold_key(order, code):
            return f"{code.lower()}:{order['source_reference']}"

        async def hold_status(order, code):
            return await db.fetchval("select status from tcg.action_required_items where dedupe_key=$1",
                                     hold_key(order, code))

        test_order, test_item = await sold(11, app_id=341262598145, source_name="341262598145")
        other, other_item = await sold(12, app_id=999888777, source_name="some-other-app")
        assert test_order["sales_channel"] is None and other["sales_channel"] is None
        assert await hold_status(test_order, "SHOPIFY_TEST_ORDER") == "OPEN"
        assert await hold_status(other, "SHOPIFY_ORDER_ORIGIN_UNKNOWN") == "OPEN"
        meta = await db.fetchval("select metadata from tcg.action_required_items where dedupe_key=$1",
                                 hold_key(test_order, "SHOPIFY_TEST_ORDER"))
        meta = json.loads(meta) if isinstance(meta, str) else meta
        assert meta["order_id"] == str(test_order["id"]) and meta["origin_app_name"] == "Shopify Claude Connector App"
        for item in (test_item, other_item):
            assert await db.fetchval("select i.status from tcg.inventory_items i join tcg.order_items oi "
                                     "on oi.inventory_id=i.id where oi.id=$1", item) == "SOLD"
            await delivered(item)
        # The webhook's hold went missing: the fee import opens it again before importing anything.
        await db.execute("delete from tcg.action_required_items where dedupe_key=$1",
                         hold_key(test_order, "SHOPIFY_TEST_ORDER"))
        asked.clear()
        sale_reconciliation._reconcile_shopify_fees_once = shopify_fee_import
        try:
            counts = await sale_reconciliation.reconcile_sales(pool, admin, limit=500)
        finally:
            sale_reconciliation._reconcile_shopify_fees_once = real_import
        assert test_order["id"] not in asked and other["id"] not in asked, asked
        assert counts["fees_held"] >= 2, counts
        assert await hold_status(test_order, "SHOPIFY_TEST_ORDER") == "OPEN"
        finance._shopify_client = no_shopify
        try:
            await expect_http(finance._reconcile_shopify_fees_once(
                pool=pool, user_id=admin, request_id="t", order_id=other["id"], owner_id=seller), 409)
        finally:
            finance._shopify_client = real_client
        await funds_release.release_due_funds(pool, admin, limit=500)
        assert "AVAILABLE" not in await by_status(test_item) and "AVAILABLE" not in await by_status(other_item)
        # The founder checks the unknown order and resolves it: an ordinary sale from then on.
        await db.execute("update tcg.action_required_items set status='RESOLVED', resolved_at=now() "
                         "where dedupe_key=$1", hold_key(other, "SHOPIFY_ORDER_ORIGIN_UNKNOWN"))
        asked.clear()
        sale_reconciliation._reconcile_shopify_fees_once = shopify_fee_import
        try:
            await sale_reconciliation.reconcile_sales(pool, admin, limit=500)
        finally:
            sale_reconciliation._reconcile_shopify_fees_once = real_import
        assert other["id"] in asked and test_order["id"] not in asked, asked
        assert await hold_status(other, "SHOPIFY_ORDER_ORIGIN_UNKNOWN") == "RESOLVED", "never reopened"
        print("test-app and unknown-app orders: card sold, fees and release held, hold restored by the fee "
              "import; resolved order proceeds")

        print("Whatnot via Shopify PostgreSQL: channel, identifiers, fee hold, fee once, release, refunds passed")
    finally:
        await pool.close()
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
