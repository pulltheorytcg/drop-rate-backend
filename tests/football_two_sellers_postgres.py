"""Football two-seller figures (24 Dec 2026) on real PostgreSQL: migration 20261224180000.

Synthetic data only. --pglite uses the repository's in-memory PGlite transport (as CI runs it; it
returns numbers as text, so counts go through int()); otherwise FOOTBALL_TWO_SELLERS_TEST_DSN must
name an empty localhost database. Applies 20261219140000 and 20261220100000 as production has them,
then checks: before the new migration the job's readiness check is false and a two-seller row is
refused by the database; the migration applies twice (idempotent); afterwards a two-seller row is
stored through the unchanged SECURITY DEFINER write, a one-seller row is still refused, admin-only
writes and no-delete still hold, and the display reads show two-seller rows only with the minimum at 2.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "tests"))
os.environ["TCG_FOOTBALL_PRICES_DISPLAY_ENABLED"] = "true"
from app import football_prices as fp  # noqa: E402
from football_listing_prices_postgres import ADMIN, OTHER, STUBS  # noqa: E402

MIGRATIONS = ROOT / "database" / "migrations"
NEW = MIGRATIONS / "20261224180000_football_two_sellers.sql"


async def refused(call, text):
    try:
        await call
    except Exception as exc:  # noqa: BLE001 - asyncpg or the PGlite transport
        assert text in str(exc), (text, str(exc))
    else:
        raise AssertionError("expected refusal: " + text)


async def as_user(db, who):
    await db.execute("reset role")
    await db.execute("set role tcg_api")
    await db.execute("select set_config('tcg.user_id',$1,false)", who)


def observations(now):
    """Card 1: three sellers. Card 2: two agreeing sellers. Card 3: two disagreeing. Card 4: one."""
    plan = {1: (300, 310, 320), 2: (1000, 1150), 3: (1000, 2500), 4: (900,)}
    rows = []
    for card, prices in plan.items():
        for seller, price in enumerate(prices, 1):
            rows.append({"provider_card_id": f"sportscardchecklist:{card}", "checklist_id": card, "parallel": None,
                         "print_run": None, "grade_company": None, "grade": None, "item_id": f"{card}-{seller}",
                         "seller_hash": f"{seller:064x}", "title": "2025-26 Topps Premier League", "condition": "Ungraded",
                         "price_gbp_minor": price, "shipping_gbp_minor": 0, "observed_at": now - timedelta(hours=1)})
    return rows


async def count(db, sql, *args):
    return int(await db.fetchval(sql, *args))


async def checks(db):
    assert not await db.fetchval("select exists(select 1 from pg_namespace where nspname='tcg')"), "database not empty"
    await db.execute(STUBS)
    await db.execute((MIGRATIONS / "20261219140000_football_listing_observations.sql").read_text())
    await db.execute((MIGRATIONS / "20261220100000_football_listing_prices.sql").read_text())
    now = datetime.now(timezone.utc)
    three, report3 = fp.price_printings(observations(now), now=now, minimum=3)
    two, report2 = fp.price_printings(observations(now), now=now, minimum=2)
    assert [r["checklist_id"] for r in three] == [1], three
    assert [r["checklist_id"] for r in two] == [1, 2], two
    assert two[1]["seller_count"] == 2 and two[1]["price_gbp_minor"] == 1000
    assert two[1]["method_version"] == fp.METHOD_VERSION_TWO and two[1]["confidence"] == "LOW"
    assert report2["outcomes"]["TWO_SELLER_SPREAD"] == 1 and report2["outcomes"]["INSUFFICIENT_COMPARABLES"] == 1

    # Before the migration: not ready, and the database itself refuses a two-seller row.
    assert not await db.fetchval(fp.TWO_SELLER_READY_SQL)
    await as_user(db, ADMIN)
    run = uuid4()
    await db.fetchval(fp.OPEN_SQL, run, now)
    await refused(db.fetchval(fp.RECORD_SQL, run, json.dumps([two[1]])), "check")
    await db.execute("reset role")

    await db.execute(NEW.read_text())
    await db.execute(NEW.read_text())                                   # idempotent
    assert await db.fetchval(fp.TWO_SELLER_READY_SQL)
    assert await count(db, """select count(*) from pg_catalog.pg_constraint
        where conrelid='tcg.football_listing_prices'::regclass and conname='football_listing_prices_seller_count_check'""") == 0
    # RLS still on, policies untouched.
    assert await db.fetchval("select relrowsecurity from pg_class where oid='tcg.football_listing_prices'::regclass")
    assert await count(db, "select count(*) from pg_policies where schemaname='tcg' and tablename='football_listing_prices'") == 2

    await as_user(db, OTHER)
    await refused(db.fetchval(fp.RECORD_SQL, run, json.dumps(two)), "FOOTBALL_PRICE_ADMIN_REQUIRED")
    await as_user(db, ADMIN)
    assert await count(db, fp.RECORD_SQL, run, json.dumps(two)) == 2
    assert await count(db, fp.RECORD_SQL, run, json.dumps(two)) == 2   # retry: same rows, newer-or-equal wins
    one = [{**two[1], "provider_card_id": "sportscardchecklist:4", "checklist_id": 4,
            "reference_key": fp.reference_key("sportscardchecklist:4"), "seller_count": 1, "sellers_before_outliers": 1}]
    await refused(db.fetchval(fp.RECORD_SQL, run, json.dumps(one)), "check")
    await db.fetchval(fp.FINISH_SQL, run, "COMPLETE", json.dumps(report2))
    await refused(db.execute("delete from tcg.football_listing_prices"), "permission denied")

    # Display reads: the minimum in force decides.
    await as_user(db, OTHER)
    keys = [fp.reference_key(f"sportscardchecklist:{n}") for n in (1, 2, 3, 4)]
    assert len(await db.fetch(fp.rows_sql(3), keys)) == 1
    assert len(await db.fetch(fp.ROWS_SQL, keys)) == 1
    shown2 = await db.fetch(fp.rows_sql(2), keys)
    assert sorted(int(r["seller_count"]) for r in shown2) == [2, 3]
    status3 = await db.fetchrow(fp.status_sql(3))
    status2 = await db.fetchrow(fp.status_sql(2))
    assert int(status3["shown_rows"]) == 1 and int(status3["shown_two_seller_printings"]) == 0
    assert int(status2["shown_rows"]) == 2 and int(status2["shown_two_seller_printings"]) == 1
    assert [int(r["seller_count"]) for r in await db.fetch(fp.sample_sql(3))] == [3]
    await db.execute("reset role")
    print("football_two_sellers_postgres: ok")


async def main(pglite=False):
    if pglite:
        from catalogue_r2_cache_postgres import PGliteConnection
        db = await PGliteConnection.open()
    else:
        import asyncpg
        dsn = os.environ["FOOTBALL_TWO_SELLERS_TEST_DSN"]
        assert urlsplit(dsn).hostname in {"127.0.0.1", "localhost"}, "local disposable databases only"
        db = await asyncpg.connect(dsn)
    try:
        await checks(db)
    finally:
        await db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pglite", action="store_true")
    asyncio.run(main(parser.parse_args().pglite))
