"""Disposable PostgreSQL: a ledger line for an order item must carry that item's owner.

Applies database/migrations/20261205160000_ledger_line_owner_matches_order_item.sql
on production's order-path schema (tests/fixtures/shopify_order_schema.sql, with
the real commission and immutability triggers):

* with one mismatched line already present, the migration refuses to install
  and changes nothing;
* on consistent data it installs (twice, safely);
* afterwards a line for another owner is refused, a line for the item's owner
  is accepted (and the commission trigger's own line passes), and a line with
  no order item is untouched.

Run in CI by .github/workflows/shopify-order-journey.yml.
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import asyncpg

from app.db import _init_connection

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = ROOT / "tests" / "fixtures" / "shopify_order_schema.sql"
MIGRATION = ROOT / "database" / "migrations" / "20261205160000_ledger_line_owner_matches_order_item.sql"
ROLES = """
do $$ begin
  if not exists(select 1 from pg_roles where rolname='tcg_api') then create role tcg_api nologin nobypassrls; end if;
  if not exists(select 1 from pg_roles where rolname='anon') then create role anon nologin; end if;
  if not exists(select 1 from pg_roles where rolname='authenticated') then create role authenticated nologin; end if;
end $$;
grant usage on schema tcg to tcg_api;
"""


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
        sql = MIGRATION.read_text(encoding="utf-8")

        # Earlier steps of this workflow share this database. Any line they left with another
        # owner than its order item would make the guard refuse to install: name them.
        if not await db.fetchval(
                "select exists(select 1 from pg_trigger where tgname='financial_ledger_order_item_owner')"):
            stray = await db.fetch(
                """select le.entry_type, le.source_key, le.notes, le.owner_id as line_owner, oi.owner_id as item_owner,
                          o.source, o.source_reference
                   from tcg.financial_ledger_entries le
                   join tcg.order_items oi on oi.id=le.order_item_id
                   join tcg.orders o on o.id=oi.order_id
                   where le.owner_id is distinct from oi.owner_id""")
            for row in stray:
                print("PRE-EXISTING MISMATCH", dict(row))
            assert not stray, f"{len(stray)} ledger line(s) written by earlier steps differ from their item's owner"

        async def owner(name):
            return await db.fetchval("insert into tcg.owners(id,display_name,owner_type,commission_bps) "
                                     "values($1,$2,'CONSIGNOR',1000) returning id", uuid4(), name)

        seller, other = await owner("Guard seller"), await owner("Guard other")
        catalogue = await db.fetchval(
            "insert into tcg.catalogue_products(identity_key,product_type,game,name,set_name) "
            "values($1,'CARD','Pokemon','Nymble','Phantasmal Flames') returning id", f"guard:{uuid4()}")

        async def sold_item(n):
            item = await db.fetchval(
                "insert into tcg.inventory_items(inventory_code,catalogue_id,owner_id,status,sale_intent,"
                "store_price_minor,condition,identity_confirmed) values($1,$2,$3,'APPROVED','FOR_SALE',300,"
                "'Near Mint',true) returning id", f"INV-GUARD-{n}-{uuid4().hex[:6]}", catalogue, seller)
            order = await db.fetchval(
                "insert into tcg.orders(source,source_reference,currency,status,placed_at) "
                "values('SHOPIFY',$1,'GBP','PAID',now()) returning id", f"guard-{n}-{uuid4().hex[:8]}")
            order_item = await db.fetchval(
                "insert into tcg.order_items(order_id,inventory_id,owner_id,sale_price_minor,sold_at) "
                "values($1,$2,$3,300,now()) returning id", order, item, seller)
            return order, order_item

        async def ledger(order, order_item, owner_id, key, entry_type="SALE_REVENUE", amount=300):
            await db.execute(
                "insert into tcg.financial_ledger_entries(owner_id,order_id,order_item_id,entry_type,amount_minor,"
                "currency,funds_status,source_key,notes) values($1,$2,$3,$4,$5,'GBP','PENDING',$6,'guard test')",
                owner_id, order, order_item, entry_type, amount, key)

        # 1. Refuses to install over a mismatched line (inside a transaction that is then undone).
        order, order_item = await sold_item(1)
        try:
            async with db.transaction():
                await ledger(order, order_item, other, f"guard-bad-{uuid4()}")
                try:
                    async with db.transaction():   # savepoint: the refusal must not abort the outer test
                        await db.execute(sql)
                except asyncpg.CheckViolationError as exc:
                    # The bad sale line and the commission line the trigger adds for the same owner.
                    assert "2 ledger line(s) differ" in str(exc), exc
                else:
                    raise AssertionError("the guard must refuse to install over a mismatched line")
                assert not await db.fetchval(
                    "select exists(select 1 from pg_trigger where tgname='financial_ledger_order_item_owner')")
                raise RuntimeError("undo")
        except RuntimeError as exc:
            assert str(exc) == "undo"
        print("mismatched line present: guard refused to install, nothing changed")

        # 2. Installs on consistent data, and is safe to apply twice.
        await db.execute(sql)
        await db.execute(sql)
        assert await db.fetchval(
            "select exists(select 1 from pg_trigger where tgname='financial_ledger_order_item_owner')")
        print("consistent data: guard installed (twice, safely)")

        # 3. Enforced from now on.
        try:
            await ledger(order, order_item, other, f"guard-wrong-{uuid4()}")
        except asyncpg.CheckViolationError as exc:
            assert "does not own order item" in str(exc), exc
        else:
            raise AssertionError("a line for another owner must be refused")
        await ledger(order, order_item, seller, f"guard-ok-{uuid4()}")
        lines = await db.fetch("select owner_id,entry_type from tcg.financial_ledger_entries where order_item_id=$1",
                               order_item)
        assert {r["owner_id"] for r in lines} == {seller}
        assert {r["entry_type"] for r in lines} >= {"SALE_REVENUE"}
        await db.execute(
            "insert into tcg.financial_ledger_entries(owner_id,entry_type,amount_minor,currency,funds_status,"
            "source_key,notes) values($1,'ADJUSTMENT',100,'GBP','AVAILABLE',$2,'no order item')",
            other, f"guard-free-{uuid4()}")
        print("guard on: other owner refused; item's owner accepted (with its commission); no-item line untouched")
        print("Ledger line owner guard PostgreSQL passed")
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
