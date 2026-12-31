"""Schema and seed helpers for the eBay channel PostgreSQL tests.

Builds production's order-path schema (tests/fixtures/shopify_order_schema.sql)
plus the real eBay migrations, in order. Two tables the eBay restore check
reads are outside that fixture; they are created here with only the columns
the check uses (clearly test stand-ins, not production DDL).
"""
from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import asyncpg

from app.db import _init_connection

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = ROOT / "tests" / "fixtures" / "shopify_order_schema.sql"
MIGRATIONS = ROOT / "database" / "migrations"
EBAY_MIGRATIONS = (
    "20260926144848_ebay_cross_channel_v1.sql",
    "20260926144947_index_ebay_cross_channel_fks.sql",
    "20261002031000_shared_ebay_order_allocation.sql",
    "20261030233511_ebay_background_channel_results.sql",
    "20261129210000_ebay_owner_ended_withdrawal.sql",
)
RESTORE_MIGRATION = "20261202120000_ebay_restore_fee_cover_price.sql"
FULFILMENTS_MIGRATION = "20261129100000_order_item_fulfilments.sql"
FEE_CHECKS_MIGRATION = "20261202170000_ebay_fee_checks.sql"
# Whatnot channel: widens tcg.orders.source and replaces tcg.record_ebay_channel_result
# (adds the WHATNOT_SOLD reason), so every eBay test runs with it applied too.
# Railway deploys code before a migration is applied, so the tests can also be
# run without it (EBAY_CHANNEL_WITHOUT_WHATNOT=1; see .github/workflows/whatnot-channel.yml).
WHATNOT_MIGRATION = "20261204120000_whatnot_channel_v1.sql"
# Whatnot sales through Whatnot's Shopify app: adds tcg.orders.sales_channel / origin columns and
# tcg.sales_channel_identifiers. The code also runs without it (the order-journey tests do).
WHATNOT_SHOPIFY_MIGRATION = "20261204170000_whatnot_shopify_sales_channel.sql"
# A ledger line for an order item must carry that item's owner (trigger on
# tcg.financial_ledger_entries): every eBay and Whatnot journey runs with it on.
LEDGER_OWNER_GUARD_MIGRATION = "20261205160000_ledger_line_owner_matches_order_item.sql"
# Whatnot's real id format (6 Dec 2026): the stored Whatnot id checks accept the client's safe set.
WHATNOT_ID_FORMAT_MIGRATION = "20261206140000_whatnot_id_format.sql"
# Korean cards are never for sale and never priced (7 Dec 2026): a trigger on tcg.inventory_items.
KOREAN_MIGRATION = "20261207140000_korean_items_never_for_sale.sql"
# Exactly the restore check that is live on main (from
# 20261103184836_optional_seller_purchase_cost.sql; the rest of that file
# alters tables outside this fixture).
MAIN_RESTORE_SOURCE = "20261103184836_optional_seller_purchase_cost.sql"

ROLES = """
do $$ begin
  if not exists(select 1 from pg_roles where rolname='tcg_api') then create role tcg_api nologin nobypassrls; end if;
  if not exists(select 1 from pg_roles where rolname='anon') then create role anon nologin; end if;
  if not exists(select 1 from pg_roles where rolname='authenticated') then create role authenticated nologin; end if;
end $$;
"""
STAND_INS = """
create table tcg.shopify_shipping_profiles(
  id uuid primary key default gen_random_uuid(), owner_id uuid not null, profile_key text not null,
  active boolean not null default true);
create table tcg.media_assets(
  id uuid primary key default gen_random_uuid(), owner_id uuid not null, inventory_id uuid, scope text,
  media_kind text, side text, rights_status text, approval_status text, source_status text,
  revoked_at timestamptz, shopify_file_status text, shopify_cdn_url text);
-- Slim copies of the library tables listing_names.LIBRARY_SQL reads for the English listing names
-- (15 Dec 2026); production has the full tables. Empty here: listing text is the catalogue row's.
create table tcg.provider_catalogue_mappings(
  id uuid primary key default gen_random_uuid(), catalogue_id uuid not null, system_code text not null,
  source_provider text not null, provider_entity_type text not null, provider_id text not null,
  provider_variant_key text not null default '', provider_language text not null default '',
  match_status text not null);
create table tcg.reference_sets(provider text, system_code text, language text, set_id text, name text,
  primary key(provider,system_code,language,set_id));
create table tcg.reference_cards(provider text, system_code text, language text, provider_id text, set_id text,
  name text, card_number text, number_key text, primary key(provider,system_code,language,provider_id));
"""
SHOP = "fqu56y-hm.myshopify.com"
LOCATION = "gid://shopify/Location/40"


def main_restore_function() -> str:
    text = (MIGRATIONS / MAIN_RESTORE_SOURCE).read_text(encoding="utf-8")
    start = text.index("create or replace function tcg.ebay_restore_ready")
    return text[start:text.index("$function$;", start) + len("$function$;")]


async def connect(env_name: str = "EBAY_CHANNEL_TEST_DSN"):
    """Connect to the disposable test database and build the schema once. Returns (db, pool)."""

    dsn = os.environ[env_name]
    url = urlsplit(dsn)
    assert url.hostname in {"127.0.0.1", "localhost"} and url.path == "/ebay_channel_test", "disposable DB only"
    db = await asyncpg.connect(dsn)
    await _init_connection(db)
    if not await db.fetchval("select exists(select 1 from pg_namespace where nspname='tcg')"):
        await db.execute(ROLES)
        await db.execute(SCHEMA.read_text(encoding="utf-8"))
        await db.execute(STAND_INS)
        for name in EBAY_MIGRATIONS:
            await db.execute((MIGRATIONS / name).read_text(encoding="utf-8"))
        await db.execute(main_restore_function())
        if not await db.fetchval("select to_regclass('tcg.order_item_fulfilments') is not null"):
            await db.execute((MIGRATIONS / FULFILMENTS_MIGRATION).read_text(encoding="utf-8"))
    if not await db.fetchval("select to_regclass('tcg.ebay_fee_checks') is not null"):
        await db.execute((MIGRATIONS / FEE_CHECKS_MIGRATION).read_text(encoding="utf-8"))
    if os.environ.get("EBAY_CHANNEL_WITHOUT_WHATNOT") != "1" and not await db.fetchval(
            "select to_regclass('tcg.whatnot_inventory_links') is not null"):
        await db.execute((MIGRATIONS / WHATNOT_MIGRATION).read_text(encoding="utf-8"))
        await db.execute((MIGRATIONS / WHATNOT_ID_FORMAT_MIGRATION).read_text(encoding="utf-8"))
    if not await db.fetchval("select to_regclass('tcg.sales_channel_identifiers') is not null"):
        await db.execute((MIGRATIONS / WHATNOT_SHOPIFY_MIGRATION).read_text(encoding="utf-8"))
    if not await db.fetchval("select exists(select 1 from pg_trigger where tgname='financial_ledger_order_item_owner')"):
        await db.execute((MIGRATIONS / LEDGER_OWNER_GUARD_MIGRATION).read_text(encoding="utf-8"))
    if not await db.fetchval("select exists(select 1 from pg_trigger where tgname='inventory_korean_never_for_sale')"):
        await db.execute((MIGRATIONS / KOREAN_MIGRATION).read_text(encoding="utf-8"))
    pool = await asyncpg.create_pool(dsn, min_size=1, max_size=6, init=_init_connection)
    return db, pool


async def apply_restore_migration(db) -> None:
    await db.execute((MIGRATIONS / RESTORE_MIGRATION).read_text(encoding="utf-8"))


class World:
    """One platform admin (a founder on 0%), one seller on 10%, and cards listed on both channels."""

    def __init__(self, db):
        self.db = db
        self.seller_user, self.seller = uuid4(), uuid4()
        self.admin = self.founder = None
        self._n = 0

    async def seed_accounts(self):
        db = self.db
        existing = await db.fetchrow(
            "select user_id,owner_id from tcg.founder_app_accounts order by founder_slot limit 1")
        if existing:
            self.admin, self.founder = existing["user_id"], existing["owner_id"]
        else:
            self.admin, self.founder = uuid4(), uuid4()
            await db.execute("insert into auth.users(id,email_confirmed_at) values($1,now())", self.admin)
            await db.execute("insert into tcg.owners(id,display_name,owner_type,commission_bps,founder_slot) "
                             "values($1,'Founder','FOUNDER',0,1)", self.founder)
            await db.execute("insert into tcg.owner_memberships(user_id,owner_id,role) "
                             "values($1,$2,'PLATFORM_ADMIN')", self.admin, self.founder)
            await db.execute("insert into tcg.founder_app_accounts(user_id,owner_id,founder_slot) "
                             "values($1,$2,1)", self.admin, self.founder)
        await db.execute("insert into auth.users(id,email_confirmed_at) values($1,now())", self.seller_user)
        await db.execute("insert into tcg.owners(id,display_name,owner_type,commission_bps) "
                         "values($1,$2,'CONSIGNOR',1000)", self.seller, f"Seller {uuid4().hex[:8]}")
        await db.execute("insert into tcg.owner_memberships(user_id,owner_id,role) values($1,$2,'OWNER')",
                         self.seller_user, self.seller)
        location = uuid4()
        self.location = location
        for owner in (self.founder, self.seller):
            await db.execute(
                "insert into tcg.shopify_shipping_profiles(owner_id,profile_key) "
                "select $1,'RAW_CARD' where not exists(select 1 from tcg.shopify_shipping_profiles "
                "where owner_id=$1 and profile_key='RAW_CARD')", owner)

    async def card(self, owner, *, store_price: int, ebay_price: int, on_shopify: bool = True,
                   restore_ready: bool = True):
        """An APPROVED card that is LIVE on eBay and (optionally) PUBLISHED on Shopify."""

        db = self.db
        self._n += 1
        tag = uuid4().hex[:10]
        n = int(tag[:7], 16)
        catalogue = await db.fetchval(
            "insert into tcg.catalogue_products(identity_key,product_type,game,name,set_name) "
            "values($1,'CARD','Pokemon','Pikachu','Base Set') returning id", f"ebay-channel:{tag}")
        item = await db.fetchval(
            """insert into tcg.inventory_items(inventory_code,catalogue_id,owner_id,status,sale_intent,
                 store_price_minor,condition,language,identity_confirmed,storage_location_id,
                 condition_review_status,condition_verified_at,condition_verified_by_user_id)
               values($1,$2,$3,'APPROVED','FOR_SALE',$4,'Near Mint','English',true,$5,
                 'VERIFIED_NEAR_MINT',now(),$6) returning id""",
            f"INV-EC-{tag}", catalogue, owner, store_price, self.location, self.admin)
        if restore_ready:
            for side in ("FRONT", "BACK"):
                await db.execute(
                    """insert into tcg.media_assets(owner_id,inventory_id,scope,media_kind,side,rights_status,
                         approval_status,source_status,shopify_file_status,shopify_cdn_url)
                       values($1,$2,'INVENTORY_ITEM','IMAGE',$3,'VERIFIED','APPROVED','ACTIVE','READY',
                         'https://cdn.test.invalid/x.jpg')""", owner, item, side)
        listing = f"listing-{tag}"
        await db.execute(
            """insert into tcg.ebay_inventory_links(inventory_id,owner_id,created_by_user_id,sku,marketplace_id,
                 category_id,state,listed_price_minor,inventory_version_snapshot,listing_id,offer_id)
               values($1,$2,$3,$4,'EBAY_GB','183454','LIVE',$5,1,$6,$7)""",
            item, owner, self.admin, f"INV-EC-{tag}", ebay_price, listing, f"offer-{tag}")
        shopify = None
        if on_shopify:
            shopify = {"product": f"gid://shopify/Product/{n}1", "variant": f"gid://shopify/ProductVariant/{n}2",
                       "inventory_item": f"gid://shopify/InventoryItem/{n}3", "product_id": int(f"{n}1"),
                       "variant_id": int(f"{n}2")}
            await db.execute(
                """insert into tcg.shopify_inventory_links(inventory_id,owner_id,created_by_user_id,listing_key,
                     allocation_priority,shop_domain,shopify_product_gid,shopify_variant_gid,
                     shopify_inventory_item_gid,shopify_location_gid,sku,sync_state,test_mode,synced_price_minor)
                   values($1,$2,$3,$4,1,$5,$6,$7,$8,$9,$10,'PUBLISHED',false,$11)""",
                item, owner, self.admin, f"inventory:{item}", SHOP, shopify["product"], shopify["variant"],
                shopify["inventory_item"], LOCATION, f"INV-EC-{tag}", store_price)
        return {"item": item, "listing": listing, "offer": f"offer-{tag}", "tag": tag, "shopify": shopify,
                "owner": owner, "store_price": store_price, "ebay_price": ebay_price}

    def ebay_order(self, order_id: str, cards, *, postage="2.90", fee=None, payment="PAID", by_hand=()):
        order = {
            "orderId": order_id, "creationDate": "2026-12-01T10:00:00.000Z", "orderPaymentStatus": payment,
            "pricingSummary": {"deliveryCost": {"value": postage, "currency": "GBP"}},
            "lineItems": [{"legacyItemId": card["listing"], "lineItemId": f"line-{card['tag']}", "quantity": 1,
                           "lineItemCost": {"value": f"{card['ebay_price'] / 100:.2f}", "currency": "GBP"}}
                          for card in cards],
        }
        if fee is not None:
            order["totalMarketplaceFee"] = {"value": fee, "currency": "GBP"}
        # Items listed on eBay by hand: (line id, price in pence, quantity). Drop Rate has no link for them.
        order["lineItems"] += [
            {"legacyItemId": f"by-hand-{line}", "lineItemId": line, "sku": f"DR-{line}", "title": f"Item {line}",
             "quantity": quantity, "lineItemCost": {"value": f"{pence / 100:.2f}", "currency": "GBP"}}
            for line, pence, quantity in by_hand]
        return order

    async def ledger(self, item):
        rows = await self.db.fetch(
            """select le.entry_type,le.amount_minor,le.funds_status,le.owner_id,le.source_key
               from tcg.financial_ledger_entries le join tcg.order_items oi on oi.id=le.order_item_id
               where oi.inventory_id=$1 order by le.created_at,le.entry_type""", item)
        return [dict(row) for row in rows]

    async def ledger_totals(self, item):
        totals: dict[str, int] = {}
        for row in await self.ledger(item):
            totals[row["entry_type"]] = totals.get(row["entry_type"], 0) + row["amount_minor"]
        return totals
