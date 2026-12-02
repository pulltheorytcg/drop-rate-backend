"""Real PostgreSQL: the price accuracy command reads the fixture and writes nothing.

The fixture of ``price_accuracy_fixture`` is stored through the real price
tables (real migrations, row security and the guarded asking-price path), then
read by the real reader and the real command. Proves: read-only transactions,
the statement timeout, primary-key batches, row security, that no row of any
table changes, that the report equals the pure calculation, that current asking
averages are the app's own, and that coverage is ``coverage_by_line``.

Refuses a remote or non-empty database. Every record is made up.
"""
import asyncio
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

import asyncpg

from app.catalogue_coverage import ASKING_CURRENT_CTES, COVERAGE_SQL, coverage_summary
from app.db import _init_connection
from app.price_accuracy import Accumulator
from app.price_accuracy_reader import (
    CARDS_SQL, STATEMENTS, STORAGE_SQL, NothingVisible, collect, read_cards, read_coverage, read_only,
    read_storage_guides)
from scripts.price_accuracy_report import connect

import price_accuracy_fixture as fixture

ROOT = Path(__file__).resolve().parents[1]
ADMIN = UUID("00000000-0000-0000-0000-000000000001")
MIGRATIONS = (
    "20261008182234_reference_market_prices.sql", "20261112121000_reference_refresh_backoff.sql",
    "20261009144903_catalogue_daily_maintenance.sql", "20261009183154_catalogue_market_evidence.sql",
    "20261010120815_database_wide_reference_guides.sql", "20261028224708_reference_asking_prices.sql",
    "20261128140000_r2_first_cardmarket_guides.sql", "20261114100000_cardtrader_source_preflight_job.sql",
)
BASE = """
create schema tcg;create role tcg_api nologin nobypassrls;create role anon;create role authenticated;
create role service_role;create role tcg_auditor;
create function tcg.current_user_id() returns uuid language sql stable as
 $$select nullif(current_setting('tcg.user_id',true),'')::uuid$$;
create function tcg.is_platform_admin() returns boolean language sql stable as
 $$select tcg.current_user_id()='00000000-0000-0000-0000-000000000001'::uuid$$;
create table tcg.collectible_systems(code text primary key);
create table tcg.reference_sets(provider text,system_code text,language text,set_id text,name text,
 release_date date,declared_card_count int,source_url text,refreshed_at timestamptz,
 primary key(provider,system_code,language,set_id));
create table tcg.reference_cards(provider text,system_code text,language text,provider_id text,set_id text,
 name text,card_number text,number_key text,finish text,rarity text,image_url text,source_url text,
 evidence jsonb,refreshed_at timestamptz,primary key(provider,system_code,language,provider_id));
create table tcg.catalogue_products(id uuid primary key);
create table tcg.inventory_items(id uuid primary key,store_price_minor bigint,market_value_minor bigint);
create table tcg.audit_events(actor text,request_id text,action text,entity_type text,entity_id uuid,
 old_values jsonb,new_values jsonb);
grant usage on schema tcg to tcg_api;grant select on all tables in schema tcg to tcg_api;
"""
WRITE_WORDS = ("insert", "update", "delete", "truncate", "create", "alter", "drop", "copy", "grant",
               "temp", "into", "nextval", "setval", "lock", "vacuum", "refresh", "call", "do")


def plain(value):
    """Rows as plain comparable data (timestamps as UTC text)."""
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, (dict, asyncpg.Record)):
        return {key: plain(item) for key, item in dict(value).items()}
    if isinstance(value, (list, tuple)):
        return [plain(item) for item in value]
    return value


async def insert(db, table, rows):
    for row in rows:
        columns = list(row)
        values = [json.dumps(row[c]) if isinstance(row[c], (dict, list)) else row[c] for c in columns]
        await db.execute(f"insert into tcg.{table}({','.join(columns)}) values("
                         + ",".join(f"${n}" for n in range(1, len(columns) + 1)) + ")", *values)


async def store_asking(db, rows):
    """The app's guarded path: an admin run, a reserved request, history, then the cache row."""
    async with db.transaction():
        await db.execute("select set_config('tcg.user_id',$1,true)", str(ADMIN))
        run = await db.fetchval("insert into tcg.reference_asking_runs(actor_user_id) values($1) returning id", ADMIN)
        await db.fetchval("select tcg.reserve_reference_asking_request($1)", run)
        for row in rows:
            columns = list(row)
            values = [json.dumps(row[c]) if isinstance(row[c], dict) else row[c] for c in columns]
            snapshot = await db.fetchval(
                f"insert into tcg.reference_asking_history(run_id,actor_user_id,{','.join(columns)}) values($1,$2,"
                + ",".join(f"${n}" for n in range(3, len(columns) + 3)) + ") returning snapshot_id",
                run, ADMIN, *values)
            await db.execute(f"""insert into tcg.reference_asking_prices(snapshot_id,{','.join(columns)})
                select snapshot_id,{','.join(columns)} from tcg.reference_asking_history where snapshot_id=$1""",
                             snapshot)


async def database_state(db):
    tables = await db.fetch("select tablename from pg_tables where schemaname='tcg' order by 1")
    return {t["tablename"]: await db.fetchval(
        f"select md5(coalesce(jsonb_agg(to_jsonb(x) order by to_jsonb(x)::text),'[]'::jsonb)::text) "
        f"from tcg.{t['tablename']} x") for t in tables}


async def main():
    dsn = os.environ["PRICE_ACCURACY_TEST_DSN"]
    url = urlsplit(dsn)
    assert url.hostname in {"localhost", "127.0.0.1"} and url.path == "/price_accuracy_test"
    db = await asyncpg.connect(dsn)
    await _init_connection(db)
    try:
        assert not await db.fetchval("select exists(select 1 from pg_namespace where nspname='tcg')")
        await db.execute(BASE)
        for name in MIGRATIONS:
            await db.execute((ROOT / "database/migrations" / name).read_text(encoding="utf-8"))
        now = datetime.now(timezone.utc)
        await insert(db, "reference_sets", [dict(zip(("provider", "system_code", "language", "set_id", "name"), s))
                                             for s in fixture.SETS])
        await insert(db, "reference_cards", [dict(card, source_url="https://fixture.invalid/card")
                                              for card in fixture.CARDS])
        await insert(db, "reference_market_prices", fixture.market_prices(now))
        await insert(db, "reference_catalogue_prices", fixture.catalogue_prices(now))
        await store_asking(db, fixture.asking_prices(now))
        await insert(db, "r2_first_cardmarket_guides", fixture.storage_guides(now))

        # 1. Coverage: the fixture's receipt rows are what the app's own query returns.
        measured = [{k: v for k, v in dict(row).items() if k != "oldest_check"} for row in await db.fetch(COVERAGE_SQL)]
        assert measured == fixture.COVERAGE_ITEMS, "COVERAGE_ITEMS = " + json.dumps(measured, indent=1)
        await db.execute("""insert into tcg.catalogue_job_runs(job,actor_user_id,status,report,started_at,finished_at)
            values('CATALOGUE_COVERAGE',$1,'COMPLETE',$2::jsonb,now()-interval '2 days',now()-interval '2 days'),
                  ('CATALOGUE_COVERAGE',$1,'FAILED','{}'::jsonb,now()-interval '1 hour',now()),
                  ('CATALOGUE_COVERAGE',$1,'COMPLETE',$3::jsonb,now()-interval '6 hours',now()-interval '6 hours')""",
                         ADMIN, json.dumps({"items": [], "catalogue": None}),
                         json.dumps({"items": plain(await db.fetch(COVERAGE_SQL)),
                                     "catalogue": fixture.CATALOGUE_CONTEXT}))

        # 2. The command's connection: a login that may only read, under row security.
        await db.execute("create role price_accuracy_reader login password 'disposable-ci-only' in role tcg_api")
        reader_dsn = urlunsplit(url._replace(netloc=f"price_accuracy_reader:disposable-ci-only@{url.hostname}:{url.port or 5432}"))
        before = await database_state(db)
        reader = await connect(reader_dsn)
        try:
            # Every statement is one of three SELECTs with no writing keyword.
            assert len(STATEMENTS) == 3
            for sql in STATEMENTS:
                words = set(sql.lower().replace("(", " ").replace(")", " ").replace(",", " ").split())
                assert sql.lstrip().lower().startswith("select") and not words & set(WRITE_WORDS), words & set(WRITE_WORDS)
            # The session refuses writes outright, even one its role is granted.
            await db.execute("grant insert on tcg.audit_events to tcg_api")
            for attempt in ("insert into tcg.audit_events(actor) values('x')", "create temp table t(x int)"):
                try:
                    await reader.execute(attempt)
                except asyncpg.ReadOnlySQLTransactionError:
                    pass
                else:
                    raise AssertionError("The report session accepted a write: " + attempt)
            async with read_only(reader, actor=ADMIN):
                assert await reader.fetchval("show transaction_read_only") == "on"
                assert await reader.fetchval("show statement_timeout") == "20s"
                assert await reader.fetchval("select tcg.current_user_id()") == ADMIN
            assert await reader.fetchval("select current_setting('tcg.user_id',true)") in (None, "")
            # A slow statement is cancelled by the timeout instead of holding the database.
            try:
                async with read_only(reader, actor=ADMIN, timeout_ms=100):
                    await reader.execute("select pg_sleep(2)")
            except asyncpg.QueryCanceledError:
                pass
            else:
                raise AssertionError("The statement timeout did not cancel a slow statement")
            # Row security: without a signed-in actor nothing is visible, and that is an error, not an empty report.
            try:
                await collect(reader, now=now, pause=0)
            except NothingVisible:
                pass
            else:
                raise AssertionError("An empty read produced a report")

            # 3. The SQL returns exactly the rows the pure tests are written against.
            cards = [row async for rows in read_cards(reader, actor=ADMIN, pause=0) for row in rows]
            assert plain(cards) == plain(fixture.reader_rows(now)), "Card rows differ from the fixture projection"
            storage = [row async for rows in read_storage_guides(reader, actor=ADMIN, pause=0) for row in rows]
            assert plain(storage) == plain(fixture.storage_rows(now)), "Storage rows differ from the fixture projection"

            # 4. Batches: three rows at a time reads every card once, in key order, with many short statements.
            batches = [len(rows) async for rows in read_cards(reader, actor=ADMIN, batch=3, pause=0)]
            assert sum(batches) == len(fixture.CARDS) and max(batches) == 3 and len(batches) == 8, batches
            small = [row async for rows in read_cards(reader, actor=ADMIN, batch=3, pause=0) for row in rows]
            assert plain(small) == plain(cards)
            for bad in (0, 5001):
                try:
                    await collect(reader, now=now, actor=ADMIN, batch=bad, pause=0)
                except ValueError:
                    pass
                else:
                    raise AssertionError("An unbounded batch size was accepted")
            plan = "\n".join(row[0] for row in await db.fetch(
                "explain " + CARDS_SQL, "", "", "", "", 3) + await db.fetch("explain " + STORAGE_SQL, "", 3))
            assert "reference_cards_pkey" in plan and "r2_first_cardmarket_guides_pkey" in plan, plan

            # 5. The whole report from the database equals the pure calculation on the fixture rows.
            report = await collect(reader, now=now, actor=ADMIN, pause=0)
            expected = fixture.fixture_report(now)
            assert report["coverage"].pop("receipt_started_at") and expected["coverage"].pop("receipt_started_at")
            assert report.pop("data_source") == "DATABASE" and expected.pop("data_source") == "FIXTURE"
            assert plain(report) == plain(expected), "Database report differs from the pure report"
            assert plain(await collect(reader, now=now, actor=ADMIN, batch=2, pause=0))["headline"] == report["headline"]

            # 6. Coverage is coverage_by_line of the newest completed receipt, not the older or the failed one.
            coverage = await read_coverage(reader, actor=ADMIN)
            assert coverage["by_line"] == coverage_summary(
                plain(await db.fetch(COVERAGE_SQL)), fixture.CATALOGUE_CONTEXT)["by_line"] and coverage["by_line"]

            # 7. "Current asking average" is the app's own rule: same cards as its SQL.
            app = {(r["provider"], r["system_code"], r["language"], r["provider_id"]) for r in await db.fetch(
                ASKING_CURRENT_CTES + " select provider,system_code,language,provider_id from asking_current")}
            accumulator = Accumulator(now)
            accumulator.add_cards(cards)
            mine = {tuple(f["key"].split("|")) for f in accumulator.facts() if f["asking"] and f["asking"]["current"]}
            assert mine == app and len(app) == 6, (mine, app)
            # A card added to a number group makes the stored group count stale in both.
            await db.execute("""insert into tcg.reference_cards(provider,system_code,language,provider_id,set_id,name,
                card_number,source_url) values('TCGdex','POKEMON_TCG','English','base1-16-b','base1','Zapdos','16/102',
                'https://fixture.invalid/card')""")
            after_twin = [row async for rows in read_cards(reader, actor=ADMIN, pause=0) for row in rows]
            accumulator = Accumulator(now)
            accumulator.add_cards(after_twin)
            mine = {tuple(f["key"].split("|")) for f in accumulator.facts() if f["asking"] and f["asking"]["current"]}
            app = {(r["provider"], r["system_code"], r["language"], r["provider_id"]) for r in await db.fetch(
                ASKING_CURRENT_CTES + " select provider,system_code,language,provider_id from asking_current")}
            assert mine == app and len(app) == 5 and ("TCGdex", "POKEMON_TCG", "English", "base1-16") not in app
            await db.execute("delete from tcg.reference_cards where provider_id='base1-16-b'")
        finally:
            await reader.close()

        # 8. The real command, as a person runs it.
        with tempfile.TemporaryDirectory() as folder:
            environment = dict(os.environ, PYTHONPATH=str(ROOT / "backend"), TCG_DATABASE_URL=reader_dsn,
                               PRICE_ACCURACY_ACTOR_USER_ID=str(ADMIN))
            command = [sys.executable, str(ROOT / "backend/scripts/price_accuracy_report.py"), "--out-dir", folder]
            done = subprocess.run(command, env=environment, capture_output=True, text=True, timeout=120)
            assert done.returncode == 0, done.stderr
            stem = Path(folder) / ("PRICE_ACCURACY_" + datetime.now(timezone.utc).strftime("%Y%m%d"))
            written = sorted(path.name for path in Path(folder).iterdir())
            assert len(written) == 2 and {Path(n).suffix for n in written} == {".md", ".json"}, written
            summary = json.loads(next(Path(folder).glob("*.json")).read_text())
            assert summary["headline"] == plain(report)["headline"] and summary["data_source"] == "DATABASE"
            assert summary["prices_changed"] == 0 and summary["store_price_updates"] == 0
            markdown = next(Path(folder).glob("*.md")).read_text()
            assert "do not commit" in markdown and "## Hand-check sample" in markdown and stem.name[:15] in str(stem)
            # Scoring a sample needs no database.
            scored = subprocess.run(command[:2] + ["--score", str(next(Path(folder).glob("*.md")))],
                                    env=dict(environment, TCG_DATABASE_URL=""), capture_output=True, text=True)
            assert scored.returncode == 0 and json.loads(scored.stdout)["checked"] == 0, scored.stderr
            # Failures: no secret in the output, a non-zero exit, and no file.
            for change, code in ((dict(TCG_DATABASE_URL=""), 2),
                                 (dict(PRICE_ACCURACY_ACTOR_USER_ID=""), 1),
                                 (dict(TCG_DATABASE_URL=reader_dsn.replace("disposable-ci-only", "wrong-secret-word")), 1)):
                failed = subprocess.run(command[:2] + ["--out-dir", folder + "/none"], env=dict(environment, **change),
                                        capture_output=True, text=True, timeout=120)
                assert failed.returncode == code and not Path(folder, "none").exists(), failed.stderr
                assert "disposable-ci-only" not in failed.stderr + failed.stdout
                assert "wrong-secret-word" not in failed.stderr + failed.stdout

        # 9. Nothing was written: every row of every table is as it was.
        assert await database_state(db) == before, "The report changed the database"
        assert not await db.fetchval("select count(*) from pg_class where relpersistence='t'")
        print("PASS: price accuracy report on real PostgreSQL: read-only transactions, statement timeout, "
              "row security, primary-key batches, coverage_by_line receipt, app asking rule, "
              "database report equals pure report, command writes two files and no database row")
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
