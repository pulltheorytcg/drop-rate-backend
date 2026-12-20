"""Disposable PostgreSQL contract test for 20261220100000_football_listing_prices.sql.

Run with FOOTBALL_PRICES_TEST_DSN=postgresql://postgres@127.0.0.1:5432/<empty database>.
Refuses a remote or non-empty database. Builds only the objects the two football migrations lean
on (roles, tcg.current_user_id, tcg.is_platform_admin, a cut-down tcg.reference_asking_runs and
tcg.r2_first_cardmarket_guides), applies 20261219140000 and 20261220100000 (twice: idempotent),
then checks single flight, admin-only writes, newer-wins, no delete, read for signed-in users,
and that the value-order SQL ranks football rows through the value index. No provider requests.
Run on 20 Dec 2026 against a local PostgreSQL 16: passes.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import asyncpg

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
os.environ["TCG_FOOTBALL_PRICES_DISPLAY_ENABLED"] = "true"
from app import football_prices as fp  # noqa: E402
from app import r2_first_value_sort as vs  # noqa: E402

ADMIN, OTHER = "00000000-0000-0000-0000-000000000001", "00000000-0000-0000-0000-000000000002"
STUBS = """
do $$ begin
 if not exists(select 1 from pg_roles where rolname='tcg_api') then create role tcg_api; end if;
 if not exists(select 1 from pg_roles where rolname='anon') then create role anon; end if;
 if not exists(select 1 from pg_roles where rolname='authenticated') then create role authenticated; end if;
 if not exists(select 1 from pg_roles where rolname='service_role') then create role service_role; end if;
end $$;
create schema tcg;
grant usage on schema tcg to tcg_api;
create function tcg.current_user_id() returns uuid language sql stable as
 $$ select nullif(current_setting('tcg.user_id', true), '')::uuid $$;
create function tcg.is_platform_admin() returns boolean language sql stable as
 $$ select tcg.current_user_id()='00000000-0000-0000-0000-000000000001'::uuid $$;
create table tcg.reference_asking_runs(id uuid primary key, actor_user_id uuid not null,
 status text not null default 'RUNNING', requests integer not null default 0);
create table tcg.r2_first_cardmarket_guides(reference_key text primary key, system_code text,
 source_manifest_sha256 text, market_value_minor bigint, observed_at timestamptz, expires_at timestamptz);
grant select on tcg.r2_first_cardmarket_guides to tcg_api;
"""


async def refused(call, text):
    try:
        await call
    except asyncpg.PostgresError as exc:
        assert text in str(exc), (text, str(exc))
    else:
        raise AssertionError("expected refusal: " + text)


async def as_user(db, who):
    await db.execute("reset role")
    await db.execute("set role tcg_api")
    await db.execute("select set_config('tcg.user_id',$1,false)", who)


def observations(now):
    rows = []
    for card, price in ((1, 300), (2, 6499), (3, 1000)):
        for seller in range(1, 4):
            rows.append({"provider_card_id": f"sportscardchecklist:{card}", "checklist_id": card, "parallel": None,
                         "print_run": None, "grade_company": None, "grade": None, "item_id": f"{card}-{seller}",
                         "seller_hash": f"{seller:064x}", "title": "2024-25 Topps Chrome", "condition": "Ungraded",
                         "price_gbp_minor": price, "shipping_gbp_minor": 0, "observed_at": now - timedelta(hours=1)})
    return rows


async def main():
    dsn = os.environ["FOOTBALL_PRICES_TEST_DSN"]
    assert urlsplit(dsn).hostname in {"127.0.0.1", "localhost"}, "local disposable databases only"
    db = await asyncpg.connect(dsn)
    try:
        assert not await db.fetchval("select count(*) from pg_namespace where nspname='tcg'"), "database not empty"
        await db.execute(STUBS)
        migrations = ROOT / "database" / "migrations"
        await db.execute((migrations / "20261219140000_football_listing_observations.sql").read_text())
        prices_sql = (migrations / "20261220100000_football_listing_prices.sql").read_text()
        await db.execute(prices_sql)
        await db.execute(prices_sql)                                   # idempotent
        now = datetime.now(timezone.utc)
        rows, report = fp.price_printings(observations(now), now=now)
        assert len(rows) == 3

        await as_user(db, OTHER)
        await refused(db.fetchval(fp.OPEN_SQL, uuid4(), now), "FOOTBALL_PRICE_ADMIN_REQUIRED")
        await as_user(db, ADMIN)
        run = uuid4()
        await db.fetchval(fp.OPEN_SQL, run, now)
        await refused(db.fetchval(fp.OPEN_SQL, uuid4(), now), "FOOTBALL_PRICE_RUN_BUSY")   # single flight
        assert await db.fetchval(fp.RECORD_SQL, run, json.dumps(rows)) == 3
        assert await db.fetchval(fp.RECORD_SQL, run, json.dumps(rows)) == 3                # retry: same rows
        older = [{**row, "price_gbp_minor": 1, "low_minor": 1, "high_minor": 1,
                  "computed_at": (now - timedelta(minutes=5)).isoformat()} for row in rows]
        assert await db.fetchval(fp.RECORD_SQL, run, json.dumps(older)) == 0               # older never wins
        bad = [{**rows[0], "seller_count": 2}]
        await refused(db.fetchval(fp.RECORD_SQL, run, json.dumps(bad)), "check constraint")
        await db.fetchval(fp.FINISH_SQL, run, "COMPLETE", json.dumps(report))
        await refused(db.fetchval(fp.RECORD_SQL, run, json.dumps(rows)), "FOOTBALL_PRICE_RUNNING_RUN_REQUIRED")
        await refused(db.execute("delete from tcg.football_listing_prices"), "permission denied")
        await refused(db.execute("update tcg.football_listing_prices set price_gbp_minor=1"), "permission denied")

        await as_user(db, OTHER)                                       # any signed-in reader
        assert await db.fetchval("select count(*) from tcg.football_listing_prices") == 3
        assert await db.fetchval("select count(*) from tcg.football_price_runs") == 0
        fp._READY["prices"] = True
        keys = [fp.reference_key(f"sportscardchecklist:{n}") for n in (1, 2, 3, 4)]
        keyed = await db.fetch(vs.keyed_sql(True), keys, ["a" * 64], 10, 0)
        assert [row["market_value_minor"] for row in keyed] == [6499, 1000, 300, None]
        walk = await db.fetch(vs.walk_sql(True, resume=False), ["SPORTS_CARDS"], ["a" * 64], 2)
        assert [row["market_value_minor"] for row in walk] == [6499, 1000]
        more = await db.fetch(vs.walk_sql(True, resume=True), ["SPORTS_CARDS"], ["a" * 64], 2,
                              walk[-1]["market_value_minor"], walk[-1]["reference_key"])
        assert [row["market_value_minor"] for row in more] == [300]
        assert len(await db.fetch(fp.ROWS_SQL, keys)) == 3
        await db.execute("reset role")
        plan = "\n".join(row[0] for row in await db.fetch("explain " + vs.walk_sql(True, resume=False),
                                                          ["SPORTS_CARDS"], ["a" * 64], 2))
        assert "football_listing_prices_value" in plan, plan
        print("football_listing_prices_postgres: ok")
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
