"""Disposable real PostgreSQL test of tcg.join_shopify_raw_pool_member."""
import asyncio
import json
import os
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import asyncpg

MIGRATION = "database/migrations/20261128200000_shopify_raw_pool_join_member.sql"
SHOP = "fqu56y-hm.myshopify.com"
KEY = "shopify-pool:" + "a" * 64
SKU = "DRP-" + "A" * 20
ANCHOR = ("gid://shopify/Product/900", "gid://shopify/ProductVariant/901", "gid://shopify/InventoryItem/902")
LOCATION = "gid://shopify/Location/40"
PUBLICATION = "gid://shopify/Publication/50"


async def expect_error(coro, code):
    try:
        await coro
    except asyncpg.PostgresError as exc:
        assert exc.sqlstate == code, (exc.sqlstate, str(exc))
        return
    raise AssertionError(f"expected SQLSTATE {code}")


async def main():
    dsn = os.environ["POOL_JOIN_TEST_DSN"]
    parsed = urlsplit(dsn)
    assert parsed.hostname in ("127.0.0.1", "localhost")
    assert parsed.path == "/pool_join_test"
    db = await asyncpg.connect(dsn)
    try:
        assert not await db.fetchval("select exists(select 1 from pg_namespace where nspname='tcg')")
        await db.execute("""
          create schema tcg;
          create role tcg_api nologin;
          create role anon nologin;
          create role authenticated nologin;
          create role service_role nologin;
          create table tcg.inventory_items(
            id uuid primary key, owner_id uuid not null, version integer not null,
            status text not null, sale_intent text not null);
          create table tcg.owner_memberships(
            user_id uuid, owner_id uuid, active boolean, role text);
          create table tcg.automation_events(
            id uuid primary key, owner_id uuid, event_type text, schema_version integer,
            status text, aggregate_type text, aggregate_id text, idempotency_key text,
            payload jsonb);
          create table tcg.shopify_inventory_links(
            id uuid primary key default gen_random_uuid(),
            inventory_id uuid not null unique references tcg.inventory_items(id),
            owner_id uuid not null, listing_key text not null,
            allocation_priority integer not null, shop_domain text not null,
            shopify_product_gid text not null, shopify_variant_gid text not null,
            shopify_inventory_item_gid text not null, shopify_location_gid text,
            shopify_publication_gid text, sku text, sync_state text not null,
            test_mode boolean not null default false, synced_price_minor bigint,
            reserved_order_reference text, reserved_line_reference text,
            last_synced_at timestamptz, version integer not null default 1,
            unique(listing_key, allocation_priority));
          create table tcg.audit_events(
            id bigserial primary key, actor text, request_id text, action text,
            entity_type text, entity_id uuid, old_values jsonb, new_values jsonb);
        """)
        sql = (Path(__file__).parents[1] / MIGRATION).read_text()
        await db.execute(sql)
        await db.execute(sql)  # replay is safe

        seller, buyer_owner, admin = uuid4(), uuid4(), uuid4()
        old, new, third, stray = uuid4(), uuid4(), uuid4(), uuid4()
        for item, owner in ((old, seller), (new, buyer_owner), (third, seller), (stray, seller)):
            await db.execute(
                "insert into tcg.inventory_items values($1,$2,4,'APPROVED','FOR_SALE')", item, owner)
        await db.execute(
            "insert into tcg.owner_memberships values($1,$2,true,'PLATFORM_ADMIN')", admin, buyer_owner)

        async def link(item, owner, state, product, listing, priority=1, sku="INV-X"):
            return await db.fetchval(
                """insert into tcg.shopify_inventory_links(
                     inventory_id,owner_id,listing_key,allocation_priority,shop_domain,
                     shopify_product_gid,shopify_variant_gid,shopify_inventory_item_gid,
                     shopify_location_gid,shopify_publication_gid,sku,sync_state,synced_price_minor)
                   values($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,499) returning id""",
                item, owner, listing, priority, SHOP, *product, LOCATION, PUBLICATION, sku, state)

        old_link = await link(old, seller, "PUBLISHED", ANCHOR, f"inventory:{old}", sku="INV-OLD")
        await link(new, buyer_owner, "DRAFT",
                   ("gid://shopify/Product/10", "gid://shopify/ProductVariant/20", "gid://shopify/InventoryItem/30"),
                   f"inventory:{new}", sku="INV-NEW")

        async def call(inventory, owner, members, *, user=None, event=None, key=KEY, version=4):
            return await db.fetchval(
                """select tcg.join_shopify_raw_pool_member(
                     $1,$2,$3,$4,$5,'req',$6,$7,499,$8,$9,$10,$11,$12,$13,$14::jsonb)""",
                inventory, owner, version, user, event, key, SKU, SHOP, *ANCHOR,
                LOCATION, PUBLICATION, json.dumps(members))

        async def version_of(link_id):
            return await db.fetchval("select version from tcg.shopify_inventory_links where id=$1", link_id)

        members = [{"link_id": str(old_link), "version": await version_of(old_link)}]

        # Actor rules mirror single-copy publication.
        await expect_error(call(new, buyer_owner, members), "23514")
        await expect_error(call(new, buyer_owner, members, user=uuid4()), "42501")
        # Wrong owner for the new copy.
        await expect_error(call(new, seller, members, user=admin), "23503")
        # Stale inventory version.
        await expect_error(call(new, buyer_owner, members, user=admin, version=3), "55000")
        # Invalid pool identity.
        await expect_error(call(new, buyer_owner, members, user=admin, key="inventory:x"), "22023")
        # Stale member version.
        await expect_error(call(new, buyer_owner, [{"link_id": str(old_link), "version": 99}], user=admin), "55000")
        # A live copy on the shared variant that the caller did not see.
        stray_link = await link(stray, seller, "PUBLISHED", ANCHOR, f"inventory:{stray}", sku="INV-STRAY")
        await expect_error(call(new, buyer_owner, members, user=admin), "55000")
        await db.execute("delete from tcg.shopify_inventory_links where id=$1", stray_link)
        # A member reserved by a checkout.
        await db.execute("update tcg.shopify_inventory_links set reserved_order_reference='o1' where id=$1", old_link)
        await expect_error(call(new, buyer_owner, members, user=admin), "55000")
        await db.execute("update tcg.shopify_inventory_links set reserved_order_reference=null where id=$1", old_link)
        assert await db.fetchval("select count(*) from tcg.audit_events") == 0

        # Happy path: single live copy becomes a pool of two.
        result = json.loads(await call(new, buyer_owner, members, user=admin))
        assert result["sync_state"] == "PUBLISHED"
        assert result["listing_key"] == KEY and result["sku"] == SKU
        assert result["allocation_priority"] == 2
        assert (result["shopify_product_gid"], result["shopify_variant_gid"],
                result["shopify_inventory_item_gid"]) == ANCHOR
        old_row = await db.fetchrow("select * from tcg.shopify_inventory_links where id=$1", old_link)
        assert old_row["listing_key"] == KEY and old_row["sku"] == SKU
        assert old_row["allocation_priority"] == 1 and old_row["owner_id"] == seller
        actions = [r["action"] for r in await db.fetch("select action from tcg.audit_events order by id")]
        assert actions == ["SHOPIFY_RAW_POOL_LINK_CONSOLIDATED", "SHOPIFY_RAW_POOL_MEMBER_JOINED"]
        assert all(r["actor"] == str(admin) for r in await db.fetch("select actor from tcg.audit_events"))

        # Idempotent retry: no further change or audit.
        again = json.loads(await call(new, buyer_owner, members, user=admin))
        assert again["id"] == result["id"] and again["version"] == result["version"]
        assert await db.fetchval("select count(*) from tcg.audit_events") == 2

        # A third copy joins through the exact automation event; pool members keep priorities.
        event = uuid4()
        await db.execute(
            """insert into tcg.automation_events values(
                 $1,$2,'inventory.approved',1,'DISPATCHING','INVENTORY_ITEM',$3,$4,$5::jsonb)""",
            event, seller, str(third), f"inventory.approved:{third}:v4",
            json.dumps({"inventory_id": str(third), "status": "APPROVED", "version": "4"}))
        await link(third, seller, "DRAFT",
                   ("gid://shopify/Product/11", "gid://shopify/ProductVariant/21", "gid://shopify/InventoryItem/31"),
                   f"inventory:{third}", sku="INV-THIRD")
        live = await db.fetch(
            "select id,version from tcg.shopify_inventory_links where shopify_variant_gid=$1 and sync_state='PUBLISHED' order by allocation_priority",
            ANCHOR[1])
        third_result = json.loads(await call(
            third, seller, [{"link_id": str(r["id"]), "version": r["version"]} for r in live], event=event))
        assert third_result["allocation_priority"] == 3
        assert await db.fetchval("select count(*) from tcg.audit_events") == 3
        assert await db.fetchval(
            "select actor from tcg.audit_events order by id desc limit 1") == f"automation:{event}"
        priorities = [r["allocation_priority"] for r in await db.fetch(
            "select allocation_priority from tcg.shopify_inventory_links where listing_key=$1 order by 1", KEY)]
        assert priorities == [1, 2, 3]

        # Physical inventory rows were never changed.
        assert await db.fetchval("select count(*) from tcg.inventory_items where version<>4") == 0

        # Only the API role may execute it.
        assert await db.fetchval(
            "select has_function_privilege('tcg_api', to_regprocedure($1), 'execute')",
            "tcg.join_shopify_raw_pool_member(uuid,uuid,integer,uuid,uuid,text,text,text,bigint,text,text,text,text,text,text,jsonb)")
        assert not await db.fetchval(
            "select has_function_privilege('authenticated', to_regprocedure($1), 'execute')",
            "tcg.join_shopify_raw_pool_member(uuid,uuid,integer,uuid,uuid,text,text,text,bigint,text,text,text,text,text,text,jsonb)")
        print("Raw pool join PostgreSQL: actors, owner, versions, membership, reservation, idempotency, priorities and audit passed")
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
