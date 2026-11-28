"""Disposable PostgreSQL test: sellers publish their own approved items only."""
import asyncio
import json
import os
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import asyncpg

ROOT = Path(__file__).parents[1]
MIGRATIONS = [
    "database/migrations/20261128200000_shopify_raw_pool_join_member.sql",
    "database/migrations/20261128210000_seller_publication_owner_actor.sql",
]
SHOP = "fqu56y-hm.myshopify.com"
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
    dsn = os.environ["SELLER_PUBLICATION_TEST_DSN"]
    parsed = urlsplit(dsn)
    assert parsed.hostname in ("127.0.0.1", "localhost")
    assert parsed.path == "/seller_publication_test"
    db = await asyncpg.connect(dsn)
    try:
        assert not await db.fetchval("select exists(select 1 from pg_namespace where nspname='tcg')")
        await db.execute("""
          create schema tcg;
          create role tcg_api nologin;
          create role anon nologin;
          create role authenticated nologin;
          create role service_role nologin;
          create table tcg.owners(id uuid primary key, owner_type text not null);
          create table tcg.owner_memberships(
            user_id uuid, owner_id uuid references tcg.owners(id), active boolean, role text);
          create table tcg.inventory_items(
            id uuid primary key, owner_id uuid not null references tcg.owners(id),
            version integer not null, status text not null, sale_intent text not null);
          create table tcg.automation_events(
            id uuid primary key, owner_id uuid, event_type text, schema_version integer,
            status text, aggregate_type text, aggregate_id text, idempotency_key text, payload jsonb);
          create table tcg.shopify_inventory_links(
            id uuid primary key default gen_random_uuid(),
            inventory_id uuid not null unique references tcg.inventory_items(id),
            owner_id uuid not null, created_by_user_id uuid, created_by_automation_event_id uuid,
            listing_key text not null, allocation_priority integer not null,
            shop_domain text not null, shopify_product_gid text not null,
            shopify_variant_gid text not null, shopify_inventory_item_gid text not null,
            shopify_location_gid text, shopify_publication_gid text, sku text,
            sync_state text not null, test_mode boolean not null default false,
            synced_price_minor bigint, reserved_order_reference text, reserved_line_reference text,
            last_synced_at timestamptz, version integer not null default 1,
            unique(listing_key, allocation_priority));
          create table tcg.audit_events(
            id bigserial primary key, actor text, request_id text, action text,
            entity_type text, entity_id uuid, old_values jsonb, new_values jsonb);
          create function tcg.current_user_id() returns uuid language sql stable as
            $$select nullif(current_setting('tcg.user_id',true),'')::uuid$$;
          create function tcg.is_platform_admin() returns boolean language sql stable as
            $$select exists(select 1 from tcg.owner_memberships
                            where user_id=tcg.current_user_id() and active and role='PLATFORM_ADMIN')$$;
        """)
        # The single-copy publication functions as they exist before this change.
        base = (ROOT / "database/migrations/20261010153600_shopify_publication_actor.sql").read_text()
        await db.execute(base)
        for name in MIGRATIONS:
            sql = (ROOT / name).read_text()
            await db.execute(sql)
        await db.execute((ROOT / MIGRATIONS[1]).read_text())  # replay is safe

        founder, seller_a, seller_b = uuid4(), uuid4(), uuid4()
        admin, user_a, user_b, lapsed = uuid4(), uuid4(), uuid4(), uuid4()
        await db.execute("insert into tcg.owners values($1,'FOUNDER'),($2,'CONSIGNOR'),($3,'CONSIGNOR')",
                         founder, seller_a, seller_b)
        await db.execute("""insert into tcg.owner_memberships values
            ($1,$4,true,'PLATFORM_ADMIN'),($2,$5,true,'OWNER'),($3,$6,true,'OWNER'),($7,$5,false,'OWNER')""",
                         admin, user_a, user_b, founder, seller_a, seller_b, lapsed)
        item_a, item_b, item_a2, draft_a = uuid4(), uuid4(), uuid4(), uuid4()
        for item, owner in ((item_a, seller_a), (item_b, seller_b), (item_a2, seller_a), (draft_a, seller_a)):
            await db.execute("insert into tcg.inventory_items values($1,$2,4,'APPROVED','FOR_SALE')", item, owner)
        await db.execute("update tcg.inventory_items set status='INSPECTION' where id=$1", draft_a)

        async def as_user(user):
            await db.execute("select set_config('tcg.user_id',$1,false)", str(user) if user else "")

        async def save(item, owner, user, product="gid://shopify/Product/1", variant="gid://shopify/ProductVariant/1",
                       inv="gid://shopify/InventoryItem/1"):
            return await db.fetchval(
                """select tcg.save_shopify_inventory_draft(
                     $1,$2,4,$3,null,'req',$4,$5,$6,$7,$8,$9,$10,'INV-X',100,false)""",
                item, owner, user, f"inventory:{item}", SHOP, product, variant, inv, LOCATION, PUBLICATION)

        async def mark(item, owner, user, product="gid://shopify/Product/1", variant="gid://shopify/ProductVariant/1",
                       inv="gid://shopify/InventoryItem/1"):
            return await db.fetchval(
                "select tcg.mark_shopify_inventory_published($1,$2,4,$3,null,'req',$4,$5,$6,100,false)",
                item, owner, user, product, variant, inv)

        # Seller A publishes their own approved item.
        await as_user(user_a)
        draft = json.loads(await save(item_a, seller_a, user_a))
        assert draft["sync_state"] == "DRAFT" and draft["created_by_user_id"] == str(user_a)
        published = json.loads(await mark(item_a, seller_a, user_a))
        assert published["sync_state"] == "PUBLISHED"
        assert json.loads(await mark(item_a, seller_a, user_a))["version"] == published["version"]  # idempotent
        assert await db.fetchval(
            "select array_agg(actor order by id) from tcg.audit_events") == [str(user_a), str(user_a)]

        # Seller A cannot publish seller B's item, whichever owner they claim.
        await expect_error(save(item_b, seller_b, user_a, product="gid://shopify/Product/2",
                                variant="gid://shopify/ProductVariant/2", inv="gid://shopify/InventoryItem/2"), "42501")
        await expect_error(save(item_b, seller_a, user_a), "23503")
        # The claimed user must be the signed-in user.
        await expect_error(save(item_a2, seller_a, user_b, product="gid://shopify/Product/3",
                                variant="gid://shopify/ProductVariant/3", inv="gid://shopify/InventoryItem/3"), "42501")
        # No signed-in user at all.
        await as_user(None)
        await expect_error(save(item_a2, seller_a, user_a, product="gid://shopify/Product/3",
                                variant="gid://shopify/ProductVariant/3", inv="gid://shopify/InventoryItem/3"), "42501")
        # An inactive membership is not enough.
        await as_user(lapsed)
        await expect_error(save(item_a2, seller_a, lapsed, product="gid://shopify/Product/3",
                                variant="gid://shopify/ProductVariant/3", inv="gid://shopify/InventoryItem/3"), "42501")
        # Approval is still required.
        await as_user(user_a)
        await expect_error(save(draft_a, seller_a, user_a, product="gid://shopify/Product/4",
                                variant="gid://shopify/ProductVariant/4", inv="gid://shopify/InventoryItem/4"), "55000")

        # A platform administrator still publishes for any owner.
        await as_user(admin)
        json.loads(await save(item_b, seller_b, admin, product="gid://shopify/Product/2",
                              variant="gid://shopify/ProductVariant/2", inv="gid://shopify/InventoryItem/2"))
        assert json.loads(await mark(item_b, seller_b, admin, product="gid://shopify/Product/2",
                                     variant="gid://shopify/ProductVariant/2",
                                     inv="gid://shopify/InventoryItem/2"))["sync_state"] == "PUBLISHED"

        # Seller A's second copy joins their live offer through the pool function.
        await as_user(user_a)
        json.loads(await save(item_a2, seller_a, user_a, product="gid://shopify/Product/3",
                              variant="gid://shopify/ProductVariant/3", inv="gid://shopify/InventoryItem/3"))
        live = await db.fetchrow("select id,version from tcg.shopify_inventory_links where inventory_id=$1", item_a)
        key, sku = "shopify-pool:" + "b" * 64, "DRP-" + "B" * 20
        join_sql = """select tcg.join_shopify_raw_pool_member(
            $1,$2,4,$3,null,'req',$4,$5,100,$6,'gid://shopify/Product/1','gid://shopify/ProductVariant/1',
            'gid://shopify/InventoryItem/1',$7,$8,$9::jsonb)"""
        members = json.dumps([{"link_id": str(live["id"]), "version": live["version"]}])
        # Seller B cannot join seller A's copy.
        await as_user(user_b)
        await expect_error(db.fetchval(join_sql, item_a2, seller_a, user_b, key, sku, SHOP, LOCATION, PUBLICATION, members), "42501")
        await as_user(user_a)
        joined = json.loads(await db.fetchval(join_sql, item_a2, seller_a, user_a, key, sku, SHOP, LOCATION, PUBLICATION, members))
        assert joined["sync_state"] == "PUBLISHED" and joined["allocation_priority"] == 2

        # The helper is a strict yes/no, never NULL.
        await as_user(None)
        assert await db.fetchval("select tcg.shopify_publication_user_allowed($1,$2)", seller_a, user_a) is False
        assert await db.fetchval("select tcg.shopify_publication_user_allowed($1,null)", seller_a) is False

        # Grants: only the API role may call the helper.
        assert await db.fetchval(
            "select has_function_privilege('tcg_api','tcg.shopify_publication_user_allowed(uuid,uuid)','execute')")
        assert not await db.fetchval(
            "select has_function_privilege('authenticated','tcg.shopify_publication_user_allowed(uuid,uuid)','execute')")
        print("Seller publication actor PostgreSQL: own item, other seller, spoofed/absent/lapsed user, approval, admin, pool join and grants passed")
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
