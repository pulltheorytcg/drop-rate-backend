"""Disposable PostgreSQL test: Drop Rate's approval clears the seller-only identity marker (plan 16 WP-B4).

Runs the exact ``seller_checks.CONFIRM_SQL`` UPDATE. After the founder
confirms a card that waited for a check, ``quick_sell.identity_basis`` must
read DROP_RATE_CONFIRMED (so a later £50+ re-list is not sent back for a
second check), every other quick_sell field must survive, and cards without
a quick_sell object must not gain one.

Run in CI by .github/workflows/shopify-order-journey.yml.
"""
from __future__ import annotations

import asyncio
import json
import os
from urllib.parse import urlsplit
from uuid import uuid4

import asyncpg

from app.db import _init_connection
from app.quick_sell import SELLER_BASIS_UNDER_LIMIT, seller_only_identity
from app.seller_checks import CONFIRM_SQL, DROP_RATE_CONFIRMED_BASIS


async def main():
    dsn = os.environ["SHOPIFY_ORDER_JOURNEY_TEST_DSN"]
    url = urlsplit(dsn)
    assert url.hostname in {"127.0.0.1", "localhost"} and url.path == "/shopify_order_journey_test"
    db = await asyncpg.connect(dsn)
    try:
        await _init_connection(db)
        # A private schema keeps this independent of the order-journey tables in the same database.
        await db.execute("create schema marker_probe")
        await db.execute("""
          create table marker_probe.inventory_items(
            id uuid primary key, owner_id uuid not null, inventory_code text not null,
            status text not null, sale_intent text not null, version int not null,
            identity_confirmed boolean not null default false, storage_location_id uuid,
            source_record jsonb, updated_at timestamptz not null default now())""")
        sql = CONFIRM_SQL.replace("tcg.inventory_items", "marker_probe.inventory_items")
        assert sql != CONFIRM_SQL
        owner, location = uuid4(), uuid4()
        check = json.dumps({"decision": "CONFIRMED"})

        async def card(source):
            item = uuid4()
            await db.execute(
                "insert into marker_probe.inventory_items(id,owner_id,inventory_code,status,sale_intent,version,"
                "source_record) values($1,$2,$3,'INSPECTION','FOR_SALE',5,$4::jsonb)",
                item, owner, f"INV-{item.hex[:6]}", json.dumps(source) if source is not None else None)
            return item

        async def source_of(item):
            return await db.fetchval("select source_record from marker_probe.inventory_items where id=$1", item)

        # 1. A seller-only card approved by Drop Rate.
        seller_only = {"quick_sell": {"who_posts": "SELF", "identity_basis": SELLER_BASIS_UNDER_LIMIT,
                                      "actor_user_id": "u1", "at": "2026-11-29T00:00:00Z"},
                       "recognition_run_id": "r1"}
        item = await card(seller_only)
        assert seller_only_identity(seller_only)
        row = await db.fetchrow(sql, item, owner, 5, location, check)
        assert row["status"] == "APPROVED" and row["version"] == 6
        source = await source_of(item)
        assert source["quick_sell"] == {**seller_only["quick_sell"], "identity_basis": DROP_RATE_CONFIRMED_BASIS}
        assert source["recognition_run_id"] == "r1" and source["seller_check"] == {"decision": "CONFIRMED"}
        assert not seller_only_identity(source)

        # 2. Stale version: nothing changes.
        item = await card(seller_only)
        assert await db.fetchrow(sql, item, owner, 4, location, check) is None
        assert (await source_of(item))["quick_sell"]["identity_basis"] == SELLER_BASIS_UNDER_LIMIT

        # 3. No quick_sell at all (or no source record): none is invented.
        for source in ({"recognition_run_id": "r2"}, None):
            item = await card(source)
            await db.fetchrow(sql, item, owner, 5, location, check)
            after = await source_of(item)
            assert "quick_sell" not in after and after["seller_check"] == {"decision": "CONFIRMED"}

        # 4. A malformed (non-object) quick_sell is left exactly as it was.
        item = await card({"quick_sell": "legacy"})
        await db.fetchrow(sql, item, owner, 5, location, check)
        assert (await source_of(item))["quick_sell"] == "legacy"

        print("Seller check marker PostgreSQL: seller-only marker cleared on approval; other fields, "
              "stale versions, missing and malformed quick_sell all handled")
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
