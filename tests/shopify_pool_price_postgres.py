"""PostgreSQL proof of the pooled-listing price functions (migration 20261214210000).

Runs against a disposable local database (CI workflow shopify-pool-price-sync.yml). Minimal
fixture tables; every figure is invented.
"""
from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import asyncpg

MIGRATION = Path(__file__).parents[1] / "database/migrations/20261214210000_shopify_pool_price_sync.sql"
PLAN = "select tcg.shopify_pool_price_plan($1::text[])"
RECORD = "select tcg.record_shopify_pool_price($1,$2,$3::jsonb,$4,$5)"


async def _json(connection):
    for name in ("json", "jsonb"):
        await connection.set_type_codec(name, schema="pg_catalog", encoder=json.dumps, decoder=json.loads)


async def main() -> None:
    dsn = os.environ["POOL_PRICE_TEST_DSN"]
    url = urlsplit(dsn)
    assert url.hostname in {"localhost", "127.0.0.1"} and url.path == "/pool_price_test"
    db = await asyncpg.connect(dsn)
    await _json(db)
    try:
        assert not await db.fetchval("select exists(select 1 from pg_namespace where nspname='tcg')")
        await db.execute("""
          create schema tcg;
          create role tcg_api nologin nobypassrls; create role anon; create role authenticated;
          create role service_role; create role tcg_auditor;
          create table tcg.owners(id uuid primary key, display_name text, owner_type text);
          create table tcg.inventory_items(id uuid primary key, owner_id uuid, status text, sale_intent text,
            version int, inventory_code text, store_price_minor bigint);
          create table tcg.shopify_inventory_links(id uuid primary key, inventory_id uuid, owner_id uuid,
            test_mode boolean default false, sync_state text, version int, listing_key text,
            shopify_product_gid text, shopify_variant_gid text, synced_price_minor bigint,
            last_synced_at timestamptz, reserved_order_reference text, reserved_line_reference text,
            allocation_priority int, linked_at timestamptz, sold_at timestamptz);
          create table tcg.audit_events(id bigserial primary key, actor text, request_id text, action text,
            entity_type text, entity_id uuid, old_values jsonb, new_values jsonb);
          grant usage on schema tcg to tcg_api;
          grant select on all tables in schema tcg to tcg_api;
        """)
        sql = MIGRATION.read_text()
        await db.execute(sql)
        await db.execute(sql)  # re-runnable
        for function in ("tcg.shopify_pool_price_plan(text[])",
                         "tcg.record_shopify_pool_price(text,text,jsonb,bigint,text)"):
            assert await db.fetchval("select has_function_privilege('tcg_api',$1,'execute')", function)
            for role in ("anon", "authenticated", "service_role", "tcg_auditor"):
                assert not await db.fetchval("select has_function_privilege($1,$2,'execute')", role, function)

        founder, consignor = uuid4(), uuid4()
        await db.execute("insert into tcg.owners values($1,'Founder','FOUNDER'),($2,'Consignor','CONSIGNOR')",
                         founder, consignor)
        base = datetime(2026, 12, 1, tzinfo=timezone.utc)
        seq = iter(range(1000))

        async def copy(key, price, synced, *, owner=founder, priority=None, status="APPROVED",
                       intent="FOR_SALE", state="PUBLISHED", test=False, sold=False, reserved=False,
                       variant=None):
            n = next(seq)
            item, link = uuid4(), uuid4()
            await db.execute("insert into tcg.inventory_items values($1,$2,$3,$4,1,$5,$6)",
                             item, owner, status, intent, f"INV-{n}", price)
            await db.execute(
                """insert into tcg.shopify_inventory_links(id,inventory_id,owner_id,test_mode,sync_state,version,
                     listing_key,shopify_product_gid,shopify_variant_gid,synced_price_minor,allocation_priority,
                     linked_at,sold_at,reserved_order_reference)
                   values($1,$2,$3,$4,$5,1,$6,$7,$8,$9,$10,$11,$12,$13)""",
                link, item, owner, test, state, key, f"gid://shopify/Product/{key}",
                variant or f"gid://shopify/ProductVariant/{key}", synced, priority if priority is not None else n,
                base + timedelta(minutes=n), base if sold else None, "order-1" if reserved else None)
            return item, link

        P = "shopify-pool:"
        # Agree: all copies 410, Shopify recorded 100 → READY at 410.
        for _ in range(3):
            await copy(P + "agree", 410, 100)
        # Sold copy at another price and a test copy are not live members.
        await copy(P + "agree", 999, 100, sold=True)
        await copy(P + "agree", 111, 100, test=True)
        # In step.
        await copy(P + "instep", 150, 150)
        await copy(P + "instep", 150, 150)
        # Disagree: founder 300 sells first, consignor 500 after → HELD (consignor never sold at 300).
        await copy(P + "disagree", 300, 100, priority=1)
        await copy(P + "disagree", 500, 100, owner=consignor, priority=2)
        # A copy no longer for sale.
        await copy(P + "notforsale", 300, 100)
        await copy(P + "notforsale", 300, 100, intent="PERSONAL_COLLECTION")
        # Missing Store Price.
        await copy(P + "noprice", None, 100)
        # Reserved for a buyer mid-checkout.
        await copy(P + "reserved", 400, 100)
        await copy(P + "reserved", 400, 100, reserved=True)
        # Two variants under one key.
        await copy(P + "twovariants", 300, 100)
        await copy(P + "twovariants", 300, 100, variant="gid://shopify/ProductVariant/other")
        # A single (non-pooled) listing is never in the plan.
        await copy("catalogue:single", 700, 100)

        await db.execute("set role tcg_api")
        plan = {p["listing_key"]: p for p in await db.fetchval(PLAN, None)}
        statuses = {k.removeprefix(P): v["status"] for k, v in plan.items()}
        assert statuses == {
            "agree": "READY", "instep": "IN_STEP", "disagree": "HELD_PRICES_DISAGREE",
            "notforsale": "HELD_NOT_FOR_SALE", "noprice": "HELD_NO_STORE_PRICE",
            "reserved": "WAIT_RESERVED", "twovariants": "HELD_SEVERAL_VARIANTS",
        }, statuses
        agree = plan[P + "agree"]
        assert agree["copies"] == 3 and agree["target_price_minor"] == 410 and agree["recorded_price_minor"] == 100
        assert [m["store_price_minor"] for m in agree["members"]] == [410, 410, 410]
        disagree = plan[P + "disagree"]
        assert disagree["target_price_minor"] is None and disagree["owners"] == 2
        assert [m["owner_type"] for m in disagree["members"]] == ["FOUNDER", "CONSIGNOR"]
        only = await db.fetchval(PLAN, [P + "agree"])
        assert len(only) == 1 and only[0]["listing_key"] == P + "agree"

        variant = agree["shopify_variant_gid"]
        # Floor and key checks.
        for bad in ((P + "agree", variant, agree["members"], 99), ("catalogue:single", variant, [], 300)):
            try:
                await db.fetchval(RECORD, *bad, "t")
            except asyncpg.InvalidParameterValueError:
                pass
            else:
                raise AssertionError(bad)
        # Wrong variant: nothing recorded.
        assert (await db.fetchval(RECORD, P + "agree", "gid://shopify/ProductVariant/x",
                                  agree["members"], 410, "t"))["status"] == "IGNORED"
        assert await db.fetchval("select count(*) from tcg.audit_events") == 0

        # Exact plan → SYNCED; every live copy records 410; sold/test copies untouched.
        out = await db.fetchval(RECORD, P + "agree", variant, agree["members"], 410, "req-1")
        assert out == {"status": "SYNCED", "synced_price_minor": 410, "copies_changed": 3}, out
        await db.execute("reset role")
        rows = await db.fetch("""select l.synced_price_minor, l.version, l.sold_at is not null sold, l.test_mode
                                   from tcg.shopify_inventory_links l where listing_key=$1""", P + "agree")
        assert sorted((r["synced_price_minor"], r["version"]) for r in rows if not r["sold"] and not r["test_mode"]) \
            == [(410, 2)] * 3
        assert all(r["synced_price_minor"] == 100 for r in rows if r["sold"] or r["test_mode"])
        audit = await db.fetchrow("select * from tcg.audit_events")
        assert audit["action"] == "SHOPIFY_POOL_PRICE_SYNCED" and audit["request_id"] == "req-1"
        await db.execute("set role tcg_api")
        assert (await db.fetchval(PLAN, [P + "agree"]))[0]["status"] == "IN_STEP"
        # Idempotent: recording the same price again changes nothing and writes no audit row.
        again = await db.fetchval(RECORD, P + "agree", variant, agree["members"], 410, "req-2")
        assert again["copies_changed"] == 0
        assert await db.fetchval("select count(*) from tcg.audit_events") == 1

        # Stale plan: a copy changed between plan and record → RECORDED (Shopify's price still recorded).
        reserved_plan = plan[P + "reserved"]
        await db.execute("reset role")
        await db.execute("update tcg.inventory_items set version=version+1 where id=$1::uuid",
                         reserved_plan["members"][0]["inventory_id"])
        await db.execute("set role tcg_api")
        stale = await db.fetchval(RECORD, P + "reserved", reserved_plan["shopify_variant_gid"],
                                  reserved_plan["members"], 400, "req-3")
        assert stale["status"] == "RECORDED" and stale["copies_changed"] == 2
        assert await db.fetchval("select action from tcg.audit_events order by id desc limit 1") \
            == "SHOPIFY_POOL_PRICE_WRITE_RECORDED"

        # A price written that is not every copy's Store Price is recorded, never reported as SYNCED.
        dis = plan[P + "disagree"]
        out = await db.fetchval(RECORD, P + "disagree", dis["shopify_variant_gid"], dis["members"], 300, "req-4")
        assert out["status"] == "RECORDED"
        assert (await db.fetchval(PLAN, [P + "disagree"]))[0]["status"] == "HELD_PRICES_DISAGREE"

        # tcg_api cannot change links directly (only through the function).
        try:
            await db.execute("update tcg.shopify_inventory_links set synced_price_minor=1")
        except asyncpg.InsufficientPrivilegeError:
            pass
        else:
            raise AssertionError("tcg_api updated links directly")
        await db.execute("reset role")
        print("PASS: pooled price plan statuses, floor, variant, SYNCED/RECORDED, idempotency, audit, grants")
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
