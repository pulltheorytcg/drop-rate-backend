"""Disposable PostgreSQL contract test for 20261230200000_page_improver_tests.sql.

Run with PAGE_IMPROVER_TEST_DSN=postgresql://postgres@127.0.0.1:5432/<empty database>.
Refuses a remote or non-empty database. Builds the few objects the migrations lean on, applies the real
20261213235000 and then this migration twice (idempotent), and drives the real app.page_improver code
through the real functions: propose, start, keep, extend, revert, refusals, grants. Synthetic data only;
Shopify is an in-memory fake. Run on 30 Dec 2026 against a local PostgreSQL 16: passes.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import UUID

import asyncpg

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "tests")]
os.environ["TCG_CARD_PAGES_ENABLED"] = "true"
os.environ.pop("TCG_GSC_SITE_URL", None)
from app import page_improver as pi  # noqa: E402
from app.db import _init_connection  # noqa: E402
from test_page_improver import HELD, TREATABLE, Shop, handle, no_sleep  # noqa: E402

ADMIN, OTHER = UUID(int=1), UUID(int=2)
MIGRATIONS = ROOT / "database" / "migrations"
STUBS = """
do $$ declare r text; begin
 foreach r in array array['tcg_api','anon','authenticated','service_role'] loop
  if not exists(select 1 from pg_roles where rolname=r) then execute 'create role '||r; end if;
 end loop; end $$;
create schema tcg; create schema tcg_private;
grant usage on schema tcg, tcg_private to tcg_api;
create function tcg.current_user_id() returns uuid language sql stable as
 $$ select nullif(current_setting('tcg.user_id', true), '')::uuid $$;
create function tcg.is_platform_admin() returns boolean language sql stable as
 $$ select tcg.current_user_id()='00000000-0000-0000-0000-000000000001'::uuid $$;
"""


async def refused(call, text):
    try:
        await call
    except asyncpg.PostgresError as exc:
        assert text in str(exc), (text, str(exc))
    else:
        raise AssertionError("expected refusal: " + text)


async def checks(db):
    assert not await db.fetchval("select exists(select 1 from pg_namespace where nspname='tcg')"), "database not empty"
    await db.execute(STUBS)
    await db.execute((MIGRATIONS / "20261213235000_plan31_weekly_improver.sql").read_text())
    new = (MIGRATIONS / "20261230200000_page_improver_tests.sql").read_text()

    @asynccontextmanager
    async def connection(_pool, user_id, _request_id, *, readonly_snapshot=False):
        options = {"isolation": "repeatable_read", "readonly": True} if readonly_snapshot else {}
        async with db.transaction(**options):
            await db.execute("set local role tcg_api")
            await db.execute("select set_config('tcg.user_id',$1,true)", str(user_id))
            yield db

    pi.user_connection = connection
    shop = Shop(TREATABLE[:12] + HELD[:4])

    async def run(actor=ADMIN, apply=True):
        return await pi.run_pass(None, shop, actor, apply=apply, sleep=no_sleep)

    async def call(sql, *args, actor=ADMIN):
        return await pi._call(None, actor, sql, *args, write=True)

    async def shift(days):
        """Time passes: every stored date moves back together."""
        await db.execute("update tcg.search_console_rows set day = day - $1::int - 1000", days)
        await db.execute("update tcg.search_console_rows set day = day + 1000")
        await db.execute("update tcg.seo_page_changes set made_at = made_at - make_interval(days => $1),"
                         " closed_at = closed_at - make_interval(days => $1), review_after = review_after - $1", days)
        await db.execute("update tcg.page_improver_tests set started_on = started_on - $1::int, review_after = review_after - $1", days)
        await db.execute("update tcg.page_improver_passes set ran_at = ran_at - make_interval(days => $1)", days)

    async def traffic(pages, first_ago, last_ago, clicks_every, impressions):
        await db.execute("""insert into tcg.search_console_rows(day, page, query, clicks, impressions, position)
            select current_date - d, 'https://droprate.co.uk/pages/card/' || h, '',
                   case when d % $4 = 0 then 1 else 0 end, $5, 8.0
              from generate_series($2::int, $3::int) d, unnest($1::text[]) h
            on conflict (day, page, query) do update set clicks = excluded.clicks, impressions = excluded.impressions""",
                         [handle(n) for n in pages], last_ago, first_ago, clicks_every, impressions)

    async def night():
        rows = await db.fetch("select * from tcg.seo_page_changes")
        shop.night(SimpleNamespace(changes=[dict(r) | {"kind": r["page_kind"], "value": r["new_value"]} for r in rows]))

    assert (await run())["status"] == "MIGRATION_NOT_APPLIED"
    await db.execute(new)
    await db.execute(new)
    assert (await run())["status"] == "NO_SEARCH_DATA"
    assert (await run(actor=OTHER))["status"] == "NOT_ALLOWED"
    assert await db.fetchval("select count(*) from tcg.page_improver_passes") == 0

    everyone = TREATABLE[:12] + HELD[:4]
    await traffic(everyone, 90, 2, 14, 10)
    # Rows that must not matter: another page type, a malformed address, a search-level row, no position.
    await db.execute("""insert into tcg.search_console_rows(day, page, query, clicks, impressions, position) values
        (current_date - 3, 'https://droprate.co.uk/products/x', '', 9, 900, 5),
        (current_date - 3, 'https://droprate.co.uk/pages/card/Bad_Handle?x=1', '', 0, 900, 5),
        (current_date - 3, 'https://droprate.co.uk/pages/set/no-position-set', '', 0, 900, null),
        (current_date - 3, 'https://droprate.co.uk/pages/card/' || $1, 'nami price uk', 0, 900, 5)""", handle(TREATABLE[0]))

    assert await pi.pass_due(None, ADMIN) == (True, "OK")
    dry = await run(apply=False)
    assert dry["status"] == "OK" and dry["proposed"]["pages_seen"] == 17, dry
    assert dry["proposed"]["skipped"] == {"invalid_figures": 1}
    done = await run()
    test = done["proposed"]["tests"][0]
    assert test["result"] == "STARTED" and len(test["treated"]) == 10 and len(test["holdouts"]) == 4, done
    assert await pi.pass_due(None, ADMIN) == (False, "OK")
    again = await run()
    assert again["proposed"]["tests"] == [] and again["proposed"]["changed_last_7_days"] == 10

    # What the nightly page job reads through its own, unchanged function; code without the token refuses it.
    overrides = json.loads(json.dumps(await db.fetchval("select tcg_private.seo_page_overrides()")))
    assert len(overrides) == 10 and all(pi.PRICE in o["value"] for o in overrides)

    # The database's own refusals.
    start = (test["variant"], "card", "seo_title")
    today = await db.fetchval("select current_date")
    ok_page = {"handle": "spare-op01-001-english", "value": "Spare OP01-001 English Worth " + pi.PRICE, "previous": ""}

    def begin(treated, holdouts, actor=ADMIN, sql_actor=ADMIN, review=38):
        return db.fetchval(pi.START_SQL, sql_actor, *start, json.dumps(treated), json.dumps(holdouts), today,
                           today + timedelta(days=review), "A reason", "{}")

    async def as_admin(make, actor=ADMIN):
        async with connection(None, actor, ""):
            return await make()

    taken, held = test["treated"][0], test["holdouts"][0]
    await refused(as_admin(lambda: begin([taken], ["free-op01-001-english"])), "already has a live change")
    await refused(as_admin(lambda: begin([ok_page | {"handle": held}], ["free-op01-001-english"])), "is a holdout")
    await refused(as_admin(lambda: begin([ok_page], [taken["handle"]])), "already has a live change")
    await refused(as_admin(lambda: begin([ok_page], [ok_page["handle"]])), "once in a test")
    await refused(as_admin(lambda: begin([ok_page | {"value": "Spare OP01-001 English now £3.20"}], [held])), "Invalid page")
    await refused(as_admin(lambda: begin([ok_page], [])), "needs 1 to 20")
    await refused(as_admin(lambda: begin([ok_page], [held], review=5)), "Invalid test dates")
    await refused(as_admin(lambda: begin([ok_page], [held]), actor=OTHER), "Platform admin required")
    await refused(as_admin(lambda: begin([ok_page], [held], sql_actor=OTHER)), "Platform admin required")
    many = [[ok_page | {"handle": f"spare-{g}-{i}-english"} for i in range(20)] for g in range(3)]

    async def ceiling():
        async with connection(None, ADMIN, ""):
            await begin(many[0], [held])
            await begin(many[1], [held])
            await begin(many[2], [held])
    await refused(ceiling(), "Weekly ceiling")
    assert await db.fetchval("select count(*) from tcg.seo_page_changes") == 10  # all of it rolled back
    await refused(call(pi.DECIDE_SQL, test["test_id"], "KEEP", "CLEAR_WIN", "Too early", "{}", [], None), "not due")

    # 38 days on: the changed pages are clicked four times as often, the holdouts as before.
    await shift(38)
    await night()
    treated = [n for n in TREATABLE if handle(n) in {p["handle"] for p in test["treated"]}]
    await traffic(everyone, 39, 2, 14, 10)
    await traffic(treated, 31, 2, 3, 10)
    out = await run()
    decision = out["scored"]["decisions"][0]
    assert (decision["code"], decision["recorded"]) == ("CLEAR_WIN", "KEPT"), decision
    assert decision["numbers"]["changed"]["before_impressions"] == decision["numbers"]["changed"]["after_impressions"] == 2800
    assert await db.fetchval("select count(*) from tcg.seo_page_changes where status='KEPT'") == 10
    assert await call(pi.DECIDE_SQL, test["test_id"], "REVERT", "CLEAR_LOSS", "Again", "{}", [], None) == "ALREADY_DECIDED"
    record = out["proposed"]["variants"][test["variant"]]
    assert record["wins"] == 1 and record["running"] == 0
    kept_title = {p["handle"] for p in test["treated"]}
    for later in out["proposed"]["tests"]:  # a kept title stays; the description of the same page waits 56 days
        assert not kept_title & {p["handle"] for p in later["treated"]}

    # A second test, by hand, with thin data: extended once, then reverted; both decisions stored.
    second = await as_admin(lambda: begin([ok_page], ["free-op01-001-english"]))
    await shift(38)
    await traffic(everyone, 39, 2, 14, 10)
    shop.built[("card", ok_page["handle"])] = shop.built[("card", handle(TREATABLE[0]))]
    shop.built[("card", "free-op01-001-english")] = shop.built[("card", handle(HELD[0]))]
    await night()
    mine = next(d for d in (await run())["scored"]["decisions"] if d["test_id"] == second)
    assert (mine["decision"], mine["code"], mine["recorded"]) == ("EXTEND", "NOT_ENOUGH_DATA", "EXTENDED"), mine
    await shift(28)
    await traffic(everyone, 29, 2, 14, 10)
    mine = next(d for d in (await run())["scored"]["decisions"] if d["test_id"] == second)
    assert (mine["decision"], mine["recorded"], mine["numbers"]["window_days"]) == ("REVERT", "REVERTED", 56), mine
    assert await db.fetchval("select status from tcg.seo_page_changes where handle=$1", ok_page["handle"]) == "REVERTED"
    assert await db.fetchval("select count(*) from tcg.page_improver_decisions where test_id=$1", second) == 2

    # Tables and helper stay closed to the API role; the hand-run functions stay ungranted.
    for sql in ("select * from tcg.page_improver_tests", "select * from tcg.page_improver_test_pages",
                "select * from tcg.page_improver_decisions", "select * from tcg.page_improver_passes",
                "select * from tcg.seo_page_changes", f"select tcg_private.page_improver_require_actor('{ADMIN}')",
                "select tcg_private.seo_change_revert(1, 'x')"):
        await refused(as_admin(lambda sql=sql: db.execute(sql)), "permission denied")
    assert await db.fetchval("select bool_and(relrowsecurity and relforcerowsecurity) from pg_class"
                             " where relname like 'page_improver_%' and relkind='r'")
    print("page improver contract: OK")


async def main():
    dsn = os.environ["PAGE_IMPROVER_TEST_DSN"]
    assert urlsplit(dsn).hostname in {"127.0.0.1", "localhost"}, "local databases only"
    db = await asyncpg.connect(dsn)
    try:
        await _init_connection(db)
        await checks(db)
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
