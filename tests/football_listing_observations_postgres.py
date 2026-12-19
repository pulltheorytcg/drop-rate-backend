"""Disposable PostgreSQL contract test for 20261219130000_football_listing_observations.sql.

Run with FOOTBALL_LISTING_TEST_DSN=postgresql://postgres@127.0.0.1:5432/<empty database>.
Refuses a remote or non-empty database. It builds only the few objects the migration leans on
(roles, tcg.current_user_id, tcg.is_platform_admin, a cut-down tcg.reference_asking_runs), so it
proves this migration's own rules, not the whole production schema. No provider requests.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import asyncpg

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from app import football_listing_sweep as sweep  # noqa: E402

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
grant select, insert, update on tcg.reference_asking_runs to tcg_api;
"""


def row(item, **changes):
    value = {"provider_card_id": "sportscardchecklist:17", "checklist_id": 17, "scc_set_id": 5,
             "manufacturer": "Topps", "product_line": "Topps Chrome UEFA Club Competitions", "subset": None,
             "player": "Bukayo Saka", "card_number": "12", "parallel": None, "parallel_set_id": None,
             "print_run": None, "is_rookie": False, "is_autograph": False, "is_memorabilia": False,
             "grade_company": None, "grade": None, "item_id": str(item), "seller_hash": "a" * 64,
             "title": "2024-25 Topps Chrome UEFA Club Competitions Bukayo Saka #12", "condition": "Ungraded",
             "price_gbp_minor": 600, "shipping_gbp_minor": 120, "match_basis": sweep.MATCH_BASIS}
    value.update(changes)
    assert set(value) == set(sweep.COLUMNS)
    return value


async def record(db, run, rows, *, when, offset=200, completed=False, listings=None, who=ADMIN):
    async with db.transaction():
        await db.execute("select set_config('tcg.user_id',$1,true)", who)
        return await db.fetchval(sweep.RECORD_SQL, run, when, json.dumps(rows), "2024-25", "topps-chrome-ucc",
                                 offset, completed, 900, False, len(rows) if listings is None else listings,
                                 len(rows))


async def refused(call, text):
    try:
        await call
    except asyncpg.PostgresError as exc:
        assert text in str(exc), (text, str(exc))
    else:
        raise AssertionError("expected refusal: " + text)


async def main():
    dsn = os.environ["FOOTBALL_LISTING_TEST_DSN"]
    assert urlsplit(dsn).hostname in {"127.0.0.1", "localhost"}, "local disposable databases only"
    db = await asyncpg.connect(dsn)
    try:
        assert not await db.fetchval("select count(*) from pg_namespace where nspname='tcg'"), "database not empty"
        await db.execute(STUBS)
        migration = (ROOT / "database/migrations/20261219130000_football_listing_observations.sql").read_text()
        await db.execute(migration)
        await db.execute(migration)  # re-runnable
        assert await db.fetchval(sweep.READY_SQL) is True
        await db.execute("set role tcg_api")
        now = await db.fetchval("select clock_timestamp()") - timedelta(seconds=5)
        run = uuid4()
        await db.execute("insert into tcg.reference_asking_runs(id,actor_user_id) values($1,$2)", run, ADMIN)

        # No call reserved yet: nothing may be written.
        await refused(record(db, run, [row(1)], when=now), "FOOTBALL_LISTING_ACTIVE_ADMIN_RUN_REQUIRED")
        await db.execute("update tcg.reference_asking_runs set requests=1 where id=$1", run)
        # Not a platform admin; and no direct table writes for the app role at all.
        await refused(record(db, run, [row(1)], when=now, who=OTHER), "FOOTBALL_LISTING_ADMIN_REQUIRED")
        await refused(db.execute("insert into tcg.football_listing_sweep_state(season,line_slug,last_page_at,"
                                 "last_run_id) values('2024','x',now(),$1)", run), "permission denied")
        await refused(db.execute("delete from tcg.football_listing_observations"), "permission denied")

        # Happy path, then the same page again (retry): nothing stored twice, totals still move on.
        assert await record(db, run, [row(1), row(2, parallel="Gold Refractor", parallel_set_id=9, print_run=50),
                                      row(3, grade_company="PSA", grade="10")], when=now) == 3
        assert await record(db, run, [row(1), row(2), row(4)], when=now, offset=0, completed=True) == 1
        await db.execute("select set_config('tcg.user_id',$1,false)", ADMIN)
        state = dict(await db.fetchrow("select * from tcg.football_listing_sweep_state"))
        assert (state["next_offset"], state["listings_seen"], state["listings_matched"]) == (0, 6, 6)
        assert state["last_completed_at"] is not None
        stored = await db.fetch("select item_id,parallel,print_run,grade,price_basis,season,line_slug,actor_user_id"
                                " from tcg.football_listing_observations order by item_id")
        assert [r["item_id"] for r in stored] == ["1", "2", "3", "4"]
        assert (stored[1]["parallel"], stored[1]["print_run"], stored[2]["grade"]) == ("Gold Refractor", 50, "10")
        assert {r["price_basis"] for r in stored} == {"ASKING"} and str(stored[0]["actor_user_id"]) == ADMIN
        # The same listing on another day is a new observation.
        assert await record(db, run, [row(1)], when=now - timedelta(days=1)) == 1
        # A later page with no finished sweep keeps the earlier completion time.
        assert await record(db, run, [], when=now, offset=200, listings=0) == 0
        assert await db.fetchval("select last_completed_at is not null and next_offset=200 "
                                 "from tcg.football_listing_sweep_state")

        # Invalid data: every bad row refuses the whole page (nothing partly stored).
        before = await db.fetchval("select count(*) from tcg.football_listing_observations")
        for bad, text in (
                (row(9, price_gbp_minor=0), "check"), (row(9, seller_hash="bob"), "check"),
                (row(9, provider_card_id="sportscardchecklist:18"), "check"),
                (row(9, grade_company="PSA"), "check"), (row(9, grade="11", grade_company="PSA"), "check"),
                (row(9, parallel_set_id=4), "check"), (row(9, match_basis="GUESS"), "check"),
                (row(9, title=""), "check"), (row(9, print_run=0), "check")):
            await refused(record(db, run, [row(8), bad], when=now), text)
        await refused(record(db, run, [row(8)], when=now + timedelta(hours=1)), "IS_IN_FUTURE")
        await refused(record(db, run, [row(8)], when=now, listings=0), "FOOTBALL_LISTING_PAGE_INVALID")
        await refused(record(db, run, [row(i) for i in range(100, 301)], when=now), "FOOTBALL_LISTING_PAGE_INVALID")
        await refused(record(db, run, [row(8)], when=now, offset=150), "check")
        assert await db.fetchval("select count(*) from tcg.football_listing_observations") == before

        # A finished run can write nothing more; history cannot be changed even by the table owner.
        await db.execute("update tcg.reference_asking_runs set status='COMPLETE' where id=$1", run)
        await refused(record(db, run, [row(20)], when=now), "FOOTBALL_LISTING_ACTIVE_ADMIN_RUN_REQUIRED")
        await db.execute("reset role")
        await refused(db.execute("update tcg.football_listing_observations set price_gbp_minor=1"), "APPEND_ONLY")
        await refused(db.execute("delete from tcg.football_listing_observations"), "APPEND_ONLY")
        await refused(db.execute("delete from tcg.football_listing_sweep_state"), "IS_NOT_DELETED")
        # Someone signed in who is not an admin sees no rows.
        await db.execute("set role tcg_api")
        await db.execute("select set_config('tcg.user_id',$1,false)", OTHER)
        assert await db.fetchval("select count(*) from tcg.football_listing_observations") == 0
        assert await db.fetchval("select count(*) from tcg.football_listing_sweep_state") == 0
    finally:
        await db.close()
    print("football listing observations contract: OK")


if __name__ == "__main__":
    asyncio.run(main())
