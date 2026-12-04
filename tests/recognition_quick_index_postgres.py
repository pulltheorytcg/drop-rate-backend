"""Disposable PostgreSQL proof for package 24-D part 1 (migration 20261204200000).

The REAL migrations (the fingerprints table of 20261001170500 and this
package's index and two functions) are applied to a minimal base schema, and
everything is called as ``tcg_api`` for an ordinary seller (not a superuser,
RLS applies):

* the page function walks the whole table once, in keyset order, in pages of
  at most 2,000 rows whatever limit is asked for;
* it never reads the table sequentially: PostgreSQL's own per-transaction
  counters show zero sequential scans and only index scans on the fingerprints
  table for both functions;
* the card lookup returns at most 8 rows and marks a changed picture or an
  unreleased set as not current;
* a seller still cannot read the table itself (RLS unchanged);
* the app's own loader (asyncpg, bit(256)[]) builds the in-memory copy from
  those pages and finds an exact picture.

Run in CI by .github/workflows/recognition-quick-index.yml.
"""
from __future__ import annotations

import asyncio
import os
import random
import sys
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

import asyncpg

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from app import recognition_quick_index as qi  # noqa: E402

MIGRATIONS = ROOT / "database" / "migrations"
DB_NAME = "recognition_quick_index_test"
TABLE = "recognition_provider_reference_fingerprints"
SELLER, ADMIN = UUID(int=11), UUID(int=1)
ROWS = 5_000

BASE = """
do $$ begin
  if not exists(select 1 from pg_roles where rolname='postgres') then create role postgres; end if;
  if not exists(select 1 from pg_roles where rolname='tcg_api') then create role tcg_api nologin nosuperuser nobypassrls noinherit; end if;
  if not exists(select 1 from pg_roles where rolname='anon') then create role anon nologin; end if;
  if not exists(select 1 from pg_roles where rolname='authenticated') then create role authenticated nologin; end if;
  if not exists(select 1 from pg_roles where rolname='service_role') then create role service_role nologin; end if;
end $$;
create schema auth;
create table auth.users(id uuid primary key);
create schema tcg;
grant usage on schema tcg to tcg_api;
create function tcg.current_user_id() returns uuid language sql stable
    as $$ select nullif(current_setting('tcg.user_id', true), '')::uuid $$;
create function tcg.is_platform_admin() returns boolean language sql stable
    as $$ select tcg.current_user_id()='00000000-0000-0000-0000-000000000001'::uuid $$;
create function tcg.audit_recognition_change() returns trigger language plpgsql
    as $$ begin return coalesce(new, old); end $$;
create table tcg.collectible_systems(code text primary key);
create table tcg.reference_sets(
    provider text, system_code text, language text, set_id text, name text, release_date date,
    primary key(provider,system_code,language,set_id));
create table tcg.reference_cards(
    provider text, system_code text, language text, provider_id text, set_id text, name text,
    card_number text, rarity text, finish text, image_url text, source_url text, evidence jsonb,
    primary key(provider,system_code,language,provider_id));
"""


def check(condition, message):
    if not condition:
        raise AssertionError(message)


async def as_seller(connection, user=SELLER):
    await connection.execute("set local role tcg_api")
    await connection.execute("select set_config('tcg.user_id', $1, true)", str(user))


async def main() -> None:
    dsn = os.environ["RECOGNITION_QUICK_INDEX_TEST_DSN"]
    check(urlsplit(dsn).path.lstrip("/") == DB_NAME, "refusing to run outside the disposable database")
    connection = await asyncpg.connect(dsn)
    try:
        await connection.execute(BASE)
        await connection.execute((MIGRATIONS / "20261001170500_provider_reference_visual_index.sql").read_text())
        await connection.execute((MIGRATIONS / "20261204200000_recognition_quick_index.sql").read_text())
        # Applying it twice changes nothing (create ... if not exists / or replace).
        await connection.execute((MIGRATIONS / "20261204200000_recognition_quick_index.sql").read_text())

        rng = random.Random(24)
        await connection.execute("insert into auth.users values($1),($2)", SELLER, ADMIN)
        await connection.execute("insert into tcg.collectible_systems values('ONE_PIECE_CARD_GAME')")
        await connection.execute(
            "insert into tcg.reference_sets values"
            "('CardTrader','ONE_PIECE_CARD_GAME','English','OP01','Romance Dawn','2022-12-02'),"
            "('CardTrader','ONE_PIECE_CARD_GAME','English','OP99','Not out yet',current_date+30)")
        await connection.execute(
            """
            insert into tcg.reference_cards(provider,system_code,language,provider_id,set_id,name,card_number,image_url)
            select 'CardTrader','ONE_PIECE_CARD_GAME','English','ref-'||n,
                   case when n=4999 then 'OP99' else 'OP01' end,'Card '||n,'OP01-'||n,'https://images.example/'||n||'.png'
            from generate_series(1,$1) n
            """, ROWS)
        hashes = {n: [f"{rng.getrandbits(256):064x}" for _ in range(8)] for n in range(1, ROWS + 1)}
        await connection.executemany(
            f"""
            insert into tcg.{TABLE}(provider,system_code,language,provider_id,fingerprint_version,
                                   source_hashes,image_url,created_by_user_id,updated_at)
            select 'CardTrader','ONE_PIECE_CARD_GAME','English','ref-'||$1,'dhash16-multicrop-rotate-v1',
                   array(select ('x'||value)::bit(256) from unnest($2::text[]) value),
                   'https://images.example/'||$1||'.png',$3,
                   timestamptz '2026-12-01 00:00+00' + make_interval(secs => $1::integer / 7)
            """,
            [(str(n), values, ADMIN) for n, values in hashes.items()])
        # Another fingerprint version is never served.
        await connection.execute(
            f"""insert into tcg.{TABLE}(provider,system_code,language,provider_id,fingerprint_version,
                                       source_hashes,image_url,created_by_user_id)
                select provider,system_code,language,provider_id,'older-version',source_hashes,image_url,created_by_user_id
                from tcg.{TABLE} limit 50""")
        await connection.execute("update tcg.reference_cards set image_url='https://images.example/new.png' where provider_id='ref-4998'")
        await connection.execute(f"analyze tcg.{TABLE}")
        await connection.execute("analyze tcg.reference_cards")

        # 1. RLS is unchanged: a seller reads nothing from the table itself.
        async with connection.transaction():
            await as_seller(connection)
            check(await connection.fetchval(f"select count(*) from tcg.{TABLE}") == 0, "a seller must not read the table")

        # 2. Keyset walk: every row once, in order, never more than 2,000 a page;
        #    3. no sequential scan of the fingerprints table, only index scans.
        async with connection.transaction():
            await as_seller(connection)
            # The view also carries this session's counts not yet flushed (the
            # inserts and ANALYZE above), so measure the change.
            scans_sql = "select seq_scan,idx_scan from pg_stat_xact_user_tables where schemaname='tcg' and relname=$1"
            before = await connection.fetchrow(scans_sql, TABLE)
            seen, cursor, pages = [], (qi.EPOCH, qi.ZERO_ID), 0
            while True:
                rows = await connection.fetch(qi.PAGE_SQL, cursor[0], cursor[1], 999_999)
                pages += 1
                check(len(rows) <= 2_000, "a page is never more than 2,000 rows")
                seen.extend(rows)
                if len(rows) < 2_000:
                    break
                cursor = (rows[-1]["updated_at"], rows[-1]["id"])
            check(pages == 3 and len(seen) == ROWS, f"expected 3 pages and {ROWS} rows, got {pages} and {len(seen)}")
            check(len({row["id"] for row in seen}) == ROWS, "no row twice")
            check([(row["updated_at"], row["id"]) for row in seen] == sorted((row["updated_at"], row["id"]) for row in seen),
                  "keyset order")
            check(all(row["card_number"] for row in seen), "the card number comes with the row")
            # A refresh: only what changed after the stamp.
            stamp = (seen[-1]["updated_at"], seen[-1]["id"])
            check(await connection.fetch(qi.PAGE_SQL, stamp[0], stamp[1], 2_000) == [], "nothing after the stamp")
            ids = [row["id"] for row in seen[:20]]
            cards = await connection.fetch(qi.CARDS_SQL, ids)
            check(len(cards) == 8, "the card lookup returns at most 8 rows")
            scans = await connection.fetchrow(scans_sql, TABLE)
            sequential = scans["seq_scan"] - before["seq_scan"]
            check(sequential == 0, f"the fingerprints table was read sequentially {sequential} time(s)")
            check(scans["idx_scan"] - before["idx_scan"] >= pages + 2, "pages and card lookups go through indexes")
            # The check can fail: reading the table directly is counted.
            await connection.execute("reset role")
            await connection.fetchval(f"select count(*) from tcg.{TABLE} where version>0")
            check((await connection.fetchrow(scans_sql, TABLE))["seq_scan"] - before["seq_scan"] == 1, "counter works")

        # 4. current: a changed picture and an unreleased set are flagged.
        by_ref = {row["provider_id"]: row["id"] for row in await connection.fetch(
            f"select provider_id,id from tcg.{TABLE} where fingerprint_version='dhash16-multicrop-rotate-v1' "
            "and provider_id in ('ref-1','ref-4998','ref-4999')")}
        async with connection.transaction():
            await as_seller(connection)
            cards = {row["provider_id"]: row for row in await connection.fetch(qi.CARDS_SQL, list(by_ref.values()))}
        check(cards["ref-1"]["current"] is True and cards["ref-1"]["set_name"] == "Romance Dawn"
              and cards["ref-1"]["card_number"] == "OP01-1" and cards["ref-1"]["name"] == "Card 1", "card details")
        check(cards["ref-4998"]["current"] is False, "a changed picture is not current")
        check(cards["ref-4999"]["current"] is False, "an unreleased set is not current")

        # 5. The app's loader builds the copy from these pages and finds an exact picture.
        async def fetch_page(after_at, after_id, limit):
            async with connection.transaction():
                await as_seller(connection)
                return await connection.fetch(qi.PAGE_SQL, after_at, after_id, limit)

        store = qi.QuickIndexStore()
        index, why = await store.get(fetch_page, wait_seconds=60)
        check(why is None and index.rows == ROWS and not index.truncated, f"index build: {why}")
        check(store.page_queries == 3, "three page queries for 5,000 rows")
        wanted = 1234
        found = index.search(tuple(int(value, 16) for value in hashes[wanted]))
        check(found["similarity"] == 1.0 and found["id"] == by_id(seen, wanted, hashes), "the exact picture is found")
        check(qi.decide(found, min_similarity=0.94, min_margin=0.10) == "STRONG_UNIQUE_REFERENCE_MATCH", "decision")
        # A re-fingerprinted row arrives through the stamp refresh alone.
        new_hash = f"{rng.getrandbits(256):064x}"
        await connection.execute(
            f"""update tcg.{TABLE} set source_hashes=array[('x'||$1)::bit(256)],updated_at=clock_timestamp(),
                    version=version+1 where id=$2""", new_hash, UUID(found["id"]))
        store.checked_at -= qi.REFRESH_SECONDS + 1
        await store.get(fetch_page)
        await store._task
        # The fixture's rows are minutes apart, so the overlap window re-reads some; still bounded pages.
        check(4 <= store.page_queries <= 3 + qi.REFRESH_MAX_PAGES, "the refresh reads bounded pages after the stamp")
        again = store.index.search((int(new_hash, 16),))
        check(again["id"] == found["id"] and again["similarity"] == 1.0 and store.index.rows == ROWS, "refreshed row")
    finally:
        await connection.close()
    print("Recognition quick index: bounded keyset pages, no sequential scan, RLS unchanged, loader verified.")


def by_id(seen, n, hashes) -> str:
    wanted = bytes.fromhex(hashes[n][0])
    return next(row["id"].hex for row in seen if row["source_hashes"][0].bytes == wanted)


if __name__ == "__main__":
    asyncio.run(main())
