"""The two stock-picture functions on a real, disposable PostgreSQL (migration 20261205100000).

The listing sync (a platform admin who is not a member of the seller's
account) can create a catalogue stock picture and record its Shopify file
only through the functions, and only within their guards. Row security on
media_assets is unchanged: a direct insert or update by the sync still fails.
"""
import asyncio
import os
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import asyncpg

ADMIN = "00000000-0000-0000-0000-000000000001"     # the sync's actor (platform admin)
SELLER = "00000000-0000-0000-0000-000000000002"    # a member of the seller's account
ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "database/migrations/20261205100000_stock_picture_functions.sql"
URL = "https://en.onepiece-cardgame.com/images/cardlist/card/EB01-003_p2.png?251017"

SCHEMA = f"""
create extension if not exists pgcrypto;
create schema tcg;
create role tcg_api nologin nobypassrls; create role anon; create role authenticated;
create function tcg.current_user_id() returns uuid language sql stable
  as $$select nullif(current_setting('tcg.user_id',true),'')::uuid$$;
create function tcg.is_platform_admin() returns boolean language sql stable
  as $$select tcg.current_user_id()='{ADMIN}'::uuid$$;
create table tcg.owner_memberships(owner_id uuid, user_id uuid, active boolean default true);
create table tcg.catalogue_products(id uuid primary key, product_type text, name text, set_name text, card_number text);
create table tcg.inventory_items(id uuid primary key, owner_id uuid, catalogue_id uuid, status text, sale_intent text,
  grading_company text, grade text);
create table tcg.reference_cards(provider_id text, image_url text);
create table tcg.media_assets(id uuid primary key default gen_random_uuid(), owner_id uuid not null, catalogue_id uuid,
  inventory_id uuid, scope text not null, side text not null, source_type text, rights_tier text, source_provider text,
  provider_asset_id text, source_reference text, public_source_url text, permission_evidence_url text,
  media_language text, media_variant text, rights_status text, rights_basis text, approval_status text,
  approved_by_user_id uuid, approved_at timestamptz, alt_text text, created_by_user_id uuid,
  rights_verified_at timestamptz, source_status text, source_status_note text, source_checked_at timestamptz,
  shopify_file_status text not null default 'NOT_UPLOADED', shopify_file_gid text, shopify_cdn_url text,
  shopify_error text, content_sha256 text, revoked_at timestamptz, version int not null default 1,
  updated_at timestamptz default now(),
  check ((shopify_file_status='NOT_UPLOADED' and shopify_file_gid is null)
         or (shopify_file_status in ('UPLOADED','PROCESSING','READY','FAILED') and nullif(btrim(shopify_file_gid),'') is not null)));
create unique index media_assets_canonical_live_side_uidx on tcg.media_assets(owner_id, catalogue_id, side)
  where scope='CANONICAL_CARD' and approval_status<>'REJECTED' and shopify_file_status<>'FAILED';
create table tcg.audit_events(id bigserial primary key, actor text, request_id text, action text, entity_type text,
  entity_id uuid, old_values jsonb, new_values jsonb);
alter table tcg.media_assets enable row level security;
create policy own_asset_writes on tcg.media_assets to tcg_api
  using (owner_id in (select om.owner_id from tcg.owner_memberships om where om.user_id=tcg.current_user_id() and om.active))
  with check (owner_id in (select om.owner_id from tcg.owner_memberships om where om.user_id=tcg.current_user_id() and om.active));
create policy readable_assets on tcg.media_assets for select to tcg_api using (scope='CANONICAL_CARD');
grant usage on schema tcg to tcg_api;
grant select, insert, update on tcg.media_assets to tcg_api;
grant select on tcg.inventory_items, tcg.catalogue_products, tcg.reference_cards, tcg.owner_memberships to tcg_api;
"""


async def refused(db, sql, *args, code=None):
    try:
        await db.fetchval(sql, *args)
    except asyncpg.PostgresError as exc:
        assert code is None or exc.sqlstate == code, (exc.sqlstate, str(exc))
        return True
    raise AssertionError(f"not refused: {sql} {args}")


async def as_user(db, user):
    await db.execute("select set_config('tcg.user_id',$1,false)", user)


async def main():
    dsn = os.environ["STOCK_PICTURE_TEST_DSN"]
    url = urlsplit(dsn)
    assert url.hostname in {"localhost", "127.0.0.1"} and url.path == "/stock_picture_test"
    db = await asyncpg.connect(dsn)
    try:
        assert not await db.fetchval("select exists(select 1 from pg_namespace where nspname='tcg')")
        await db.execute(SCHEMA)
        await db.execute(MIGRATION.read_text())
        owner, other_owner, cat, item = uuid4(), uuid4(), uuid4(), uuid4()
        graded, unsold, other_item = uuid4(), uuid4(), uuid4()
        await db.execute("insert into tcg.owner_memberships values($1,$2,true)", owner, SELLER)
        await db.execute("insert into tcg.catalogue_products values($1,'CARD','Kid & Killer','Promotion card','EB01-003')", cat)
        await db.executemany("insert into tcg.inventory_items values($1,$2,$3,$4,$5,$6,$7)", [
            (item, owner, cat, "APPROVED", "FOR_SALE", None, None),
            (graded, owner, cat, "APPROVED", "FOR_SALE", "PSA", "10"),
            (unsold, owner, cat, "APPROVED", "IN_COLLECTION", None, None),
            (other_item, other_owner, cat, "APPROVED", "FOR_SALE", None, None)])
        await db.executemany("insert into tcg.reference_cards values($1,$2)", [
            ("EB01-003_p2", URL), ("x", "https://assets.tcgdex.net/en/sv/sv1/1/high.png")])
        ordinary = await db.fetchval("""insert into tcg.media_assets(owner_id,catalogue_id,scope,side,approval_status,
            public_source_url,source_status_note) values($1,$2,'INVENTORY_ITEM','FRONT','APPROVED',$3,'seller photo')
            returning id""", other_owner, cat, URL)
        checks = 0

        await db.execute("set role tcg_api")
        await as_user(db, ADMIN)
        create = "select tcg.create_stock_picture($1,$2,$3,'English','EB01-003_p2','Kid & Killer')"

        # 1. The problem: as the sync, a direct insert is refused by row security (unchanged).
        assert await refused(db, """insert into tcg.media_assets(owner_id,catalogue_id,scope,side)
            values($1,$2,'CANONICAL_CARD','FRONT') returning id""", owner, cat, code="42501")
        checks += 1

        # 2. The function refuses: another owner's card, a graded card, a card not for sale, a host that is
        #    not official, a picture not in the library, a query that is not a numeric cache tag.
        assert await refused(db, create, other_item, owner, URL, code="22023")
        assert await refused(db, create, graded, owner, URL, code="22023")
        assert await refused(db, create, unsold, owner, URL, code="22023")
        assert await refused(db, create, item, owner, "https://assets.tcgdex.net/en/sv/sv1/1/high.png", code="22023")
        assert await refused(db, create, item, owner,
                             "https://en.onepiece-cardgame.com/images/cardlist/card/OP99-999.png", code="22023")
        assert await refused(db, create, item, owner, URL.replace("?251017", "?a=1"), code="22023")
        checks += 1

        # 3. A caller that is not a platform admin cannot use it, even a member of the seller's account.
        await as_user(db, SELLER)
        assert await refused(db, create, item, owner, URL, code="42501")
        await as_user(db, ADMIN)
        checks += 1

        # 4. It creates exactly one approved catalogue stock picture, marked and audited.
        media = await db.fetchval(create, item, owner, URL)
        row = await db.fetchrow("select * from tcg.media_assets where id=$1", media)
        assert row["owner_id"] == owner and row["catalogue_id"] == cat and row["scope"] == "CANONICAL_CARD"
        assert row["approval_status"] == "APPROVED" and row["rights_tier"] == "STOREFRONT_ALLOWED"
        assert row["public_source_url"] == URL and row["shopify_file_status"] == "NOT_UPLOADED"
        assert await db.fetchval(create, item, owner, URL) is None      # a second call creates nothing
        checks += 1

        record = "select tcg.record_stock_picture_file($1,$2,$3,$4,$5,$6,$7,$8)"
        # 5. Recording the file: refused on another owner's ordinary row, on bad values; done on its own row.
        assert await refused(db, record, ordinary, "READY", "gid://shopify/MediaImage/1", None, None, None, False, None,
                             code="42501")
        assert await refused(db, record, media, "DELETED", "gid://shopify/MediaImage/1", None, None, None, False, None,
                             code="22023")
        assert await refused(db, record, media, "READY", "https://evil.example/x", None, None, None, False, None,
                             code="22023")
        assert await refused(db, record, media, "READY", "gid://shopify/MediaImage/1", "https://evil.example/x.png",
                             None, None, False, None, code="22023")
        await db.fetchval(record, media, "READY", "gid://shopify/MediaImage/77", "https://cdn.shopify.com/s/x.png",
                          None, "a" * 64, False, "enlarged 2x")
        after = await db.fetchrow("select * from tcg.media_assets where id=$1", media)
        assert after["shopify_file_status"] == "READY" and after["shopify_file_gid"] == "gid://shopify/MediaImage/77"
        assert after["content_sha256"] == "a" * 64 and after["source_status_note"].endswith("· enlarged 2x")
        # Nothing else moved.
        for column in ("owner_id", "catalogue_id", "scope", "public_source_url", "approval_status", "rights_tier",
                       "source_type", "alt_text", "media_language", "media_variant"):
            assert after[column] == row[column], column
        checks += 1

        # 6. Row security is unchanged: as the sync, a direct update changes nothing.
        result = await db.execute("update tcg.media_assets set public_source_url='https://evil.example/x.png' where id=$1",
                                  media)
        assert result == "UPDATE 0"
        checks += 1

        # 7. The marker table and the functions are closed to everyone else.
        assert await refused(db, "select count(*) from tcg.stock_picture_rows", code="42501")
        await db.execute("reset role")
        await db.execute("set role anon")
        assert await refused(db, create, item, owner, URL, code="42501")
        await db.execute("reset role")
        audit = await db.fetch("select action from tcg.audit_events order by id")
        assert [r["action"] for r in audit] == ["STOCK_PICTURE_CREATED_BY_SYNC", "STOCK_PICTURE_FILE_RECORDED_BY_SYNC"]
        checks += 1
        print(f"stock picture functions: {checks} checks passed")
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
