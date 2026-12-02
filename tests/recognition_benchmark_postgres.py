"""Disposable PostgreSQL test for the founder vision benchmark (2 Dec 2026).

Runs the real candidate query (``recognition_benchmark.load_candidates``) and
the real audit migration (``20261202200000_recognition_benchmark_audit.sql``)
in in-memory PGlite, as ``tcg_api`` with row security forced, on synthetic
data. No network, provider or production database.

Checks: only scans whose latest seller answer is CONFIRMED_TOP or
CORRECTED_BY_SEARCH, with the scanned photo still stored and a known card, are
candidates, newest first, one per photo; other owners' scans stay hidden; the
query runs in a read-only transaction; the audit function records a row for a
platform admin only and refuses anything else; recognition and media tables
are byte-for-byte unchanged afterwards.

Run after npm ci --prefix tools/history-archive-verify:
    PYTHONPATH=backend:tests python tests/recognition_benchmark_postgres.py
"""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID

from app import recognition_benchmark as rb
from catalogue_r2_cache_postgres import PGliteConnection, PGliteError

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "database/migrations/20261202200000_recognition_benchmark_audit.sql"
ADMIN = UUID("30000000-0000-0000-0000-000000000001")
SELLER = UUID("30000000-0000-0000-0000-000000000002")
OUTSIDER = UUID("30000000-0000-0000-0000-000000000003")
OWNER_A = UUID("40000000-0000-0000-0000-00000000000a")
OWNER_B = UUID("40000000-0000-0000-0000-00000000000b")

SCHEMA = """
create schema tcg;
create role tcg_api nologin nosuperuser nobypassrls;
create table tcg.owners(id uuid primary key);
create table tcg.owner_memberships(user_id uuid,owner_id uuid,role text,active bool);
create function tcg.current_user_id() returns uuid language sql stable as
 $$ select nullif(current_setting('tcg.user_id', true), '')::uuid $$;
create function tcg.is_platform_admin() returns boolean language sql stable security definer
 set search_path = pg_catalog, tcg as
 $$ select exists(select 1 from tcg.owner_memberships m where m.user_id=tcg.current_user_id()
                  and m.role='PLATFORM_ADMIN' and m.active) $$;
create table tcg.catalogue_products(id uuid primary key,product_type text,game text,name text,
 card_number text,language text);
create table tcg.recognition_runs(id uuid primary key,owner_id uuid,source_image_sha256 text,
 created_at timestamptz default now());
create table tcg.recognition_feedback(id uuid primary key default gen_random_uuid(),run_id uuid,
 owner_id uuid,outcome text,selected_catalogue_id uuid,created_at timestamptz);
create table tcg.media_assets(id uuid primary key default gen_random_uuid(),owner_id uuid,
 inventory_id uuid,scope text default 'INVENTORY_ITEM',media_kind text default 'IMAGE',
 source_type text default 'CONSIGNOR_UPLOAD',source_status text default 'ACTIVE',revoked_at timestamptz,
 approval_status text default 'PENDING',shopify_file_status text default 'READY',
 shopify_cdn_url text,shopify_file_gid text,content_sha256 text,created_at timestamptz default now());
create table tcg.audit_events(id bigserial primary key,occurred_at timestamptz default now(),actor text not null,
 request_id text,action text not null,entity_type text not null,entity_id uuid not null,
 old_values jsonb,new_values jsonb);
grant usage on schema tcg to tcg_api;
grant select on tcg.owners,tcg.owner_memberships,tcg.catalogue_products to tcg_api;
grant select,insert,update on tcg.recognition_runs,tcg.media_assets to tcg_api;
grant select,insert on tcg.recognition_feedback to tcg_api;
grant execute on function tcg.current_user_id() to tcg_api;
grant execute on function tcg.is_platform_admin() to tcg_api;
alter table tcg.recognition_runs enable row level security;
alter table tcg.recognition_runs force row level security;
create policy api_read on tcg.recognition_runs for select to tcg_api using (owner_id in (
 select m.owner_id from tcg.owner_memberships m where m.user_id=tcg.current_user_id() and m.active));
alter table tcg.recognition_feedback enable row level security;
alter table tcg.recognition_feedback force row level security;
create policy api_read on tcg.recognition_feedback for select to tcg_api using (owner_id in (
 select m.owner_id from tcg.owner_memberships m where m.user_id=tcg.current_user_id() and m.active));
alter table tcg.media_assets enable row level security;
alter table tcg.media_assets force row level security;
create policy readable_assets on tcg.media_assets for select to tcg_api using (owner_id in (
 select m.owner_id from tcg.owner_memberships m where m.user_id=tcg.current_user_id() and m.active));
alter table tcg.audit_events enable row level security;
"""


def sha(n: int) -> str:
    return f"{n:064x}"


def uid(n: int) -> UUID:
    return UUID(int=n)


async def seed(db):
    await db.execute(SCHEMA)
    await db.execute(MIGRATION.read_text())
    await db.execute("insert into tcg.owners values($1),($2)", OWNER_A, OWNER_B)
    await db.execute("""insert into tcg.owner_memberships values
        ($1,$4,'PLATFORM_ADMIN',true),($2,$4,'OWNER',true),($3,$5,'OWNER',true)""",
                     ADMIN, SELLER, OUTSIDER, OWNER_A, OWNER_B)
    cards = {
        100: ("CARD", "Pokemon", "Pikachu", "025/198", "English"),
        101: ("CARD", "One Piece", "Nami", "OP01-061", None),
        102: ("CARD", "One Piece", "Luffy", "", "English"),           # no printed number: not ground truth
        103: ("SEALED", "Pokemon", "Booster box", "SV01", "English"),  # not a card
        104: ("CARD", "Not A Game", "Thing", "1/1", "English"),        # not a scan game
    }
    for key, (kind, game, name, number, language) in cards.items():
        await db.execute("insert into tcg.catalogue_products values($1,$2,$3,$4,$5,$6)",
                         uid(key), kind, game, name, number, language)

    # (run, owner, photo sha, feedback [(outcome, card, minutes ago)], photo kwargs or None)
    cases = [
        (1, OWNER_A, 1, [("CONFIRMED_TOP", 100, 10)], {"shopify_cdn_url": "https://cdn.shopify.com/a.jpg"}),
        (2, OWNER_A, 2, [("CORRECTED_BY_SEARCH", 101, 5)], {"shopify_file_gid": "gid://shopify/MediaImage/2"}),
        (3, OWNER_A, 3, [], {"shopify_cdn_url": "https://cdn.shopify.com/c.jpg"}),                 # unconfirmed
        (4, OWNER_A, 4, [("CONFIRMED_TOP", 100, 8)], None),                                         # no photo
        (5, OWNER_A, 5, [("CONFIRMED_TOP", 100, 30), ("REJECTED_ALL", None, 2)],                    # later rejected
         {"shopify_cdn_url": "https://cdn.shopify.com/e.jpg"}),
        (6, OWNER_A, 6, [("REJECTED_ALL", None, 40), ("CORRECTED_BY_SEARCH", 100, 1)],              # later corrected
         {"shopify_file_gid": "gid://shopify/MediaImage/6"}),
        (7, OWNER_A, 7, [("CORRECTED_TO_CANDIDATE", 100, 3)], {"shopify_cdn_url": "https://cdn.shopify.com/g.jpg"}),
        (8, OWNER_A, 8, [("CONFIRMED_TOP", 100, 4)],
         {"shopify_cdn_url": "https://cdn.shopify.com/h.jpg", "revoked_at": "2026-12-01T00:00:00Z"}),
        (9, OWNER_A, 9, [("CONFIRMED_TOP", 100, 4)],
         {"shopify_cdn_url": "https://cdn.shopify.com/i.jpg", "approval_status": "REJECTED"}),
        (10, OWNER_A, 10, [("CONFIRMED_TOP", 102, 4)], {"shopify_cdn_url": "https://cdn.shopify.com/j.jpg"}),
        (11, OWNER_A, 11, [("CONFIRMED_TOP", 103, 4)], {"shopify_cdn_url": "https://cdn.shopify.com/k.jpg"}),
        (12, OWNER_A, 12, [("CONFIRMED_TOP", 104, 4)], {"shopify_cdn_url": "https://cdn.shopify.com/l.jpg"}),
        (13, OWNER_A, 1, [("CONFIRMED_TOP", 100, 20)], None),         # photo 1 scanned again: one case only
        (14, OWNER_B, 14, [("CONFIRMED_TOP", 100, 0)], {"shopify_cdn_url": "https://cdn.shopify.com/n.jpg"}),
        (15, OWNER_A, 15, [("CONFIRMED_TOP", 100, 6)],                # photo saved under another owner
         {"shopify_cdn_url": "https://cdn.shopify.com/o.jpg", "owner_id": OWNER_B}),
        (16, OWNER_A, 16, [("CONFIRMED_TOP", 101, 7)],
         {"shopify_file_gid": "gid://shopify/MediaImage/16", "shopify_file_status": "FAILED"}),
    ]
    for run, owner, photo, feedback, media in cases:
        await db.execute("insert into tcg.recognition_runs(id,owner_id,source_image_sha256) values($1,$2,$3)",
                         uid(run), owner, sha(photo))
        for outcome, card, minutes in feedback:
            await db.execute("""insert into tcg.recognition_feedback(run_id,owner_id,outcome,selected_catalogue_id,created_at)
                values($1,$2,$3,$4,timestamptz '2026-12-02 12:00:00+00' - make_interval(mins => $5))""",
                             uid(run), owner, outcome, uid(card) if card else None, minutes)
        if media is not None:
            values = {"owner_id": owner, "content_sha256": sha(photo), **media}
            columns = ",".join(values)
            placeholders = ",".join(f"${i + 1}" for i in range(len(values)))
            await db.execute(f"insert into tcg.media_assets({columns}) values({placeholders})", *values.values())


@asynccontextmanager
async def as_user(db, user, *, readonly):
    async with db.transaction(isolation="repeatable_read" if readonly else None, readonly=readonly):
        await db.execute("set local role tcg_api")
        await db.execute("select set_config('tcg.user_id',$1,true)", str(user))
        await db.execute("select set_config('tcg.request_id','benchmark-pg',true)")
        yield db


async def snapshot(db):
    result = {}
    for table in ("recognition_runs", "recognition_feedback", "media_assets", "catalogue_products"):
        rows = await db.fetch(f"select * from tcg.{table} order by 1")
        result[table] = json.dumps(rows, sort_keys=True, default=str)
    return result


async def main():
    db = await PGliteConnection.open()
    try:
        await seed(db)
        before = await snapshot(db)

        async with as_user(db, ADMIN, readonly=True) as connection:
            rows = await rb.load_candidates(connection, limit=50)
        ids = [row["run_id"] for row in rows]
        # Run 6 (corrected 1 min ago) is newer than run 2 (5 min) and run 1 (10 min).
        assert [str(i) for i in ids] == [str(uid(6)), str(uid(2)), str(uid(1))], ids
        by_id = {str(row["run_id"]): row for row in rows}
        assert by_id[str(uid(2))]["shopify_file_gid"] == "gid://shopify/MediaImage/2"
        assert by_id[str(uid(2))]["language"] is None and by_id[str(uid(1))]["card_number"] == "025/198"
        assert by_id[str(uid(6))]["outcome"] == "CORRECTED_BY_SEARCH"

        async with as_user(db, ADMIN, readonly=True) as connection:
            assert [r["run_id"] for r in await rb.load_candidates(connection, limit=1)] == [ids[0]]
            chosen = await rb.load_candidates(connection, limit=20, run_ids=[uid(1), uid(3), uid(14)])
            assert [str(r["run_id"]) for r in chosen] == [str(uid(1))]

        # Another owner's member sees only their own confirmed scan.
        async with as_user(db, OUTSIDER, readonly=True) as connection:
            assert [str(r["run_id"]) for r in await rb.load_candidates(connection, limit=50)] == [str(uid(14))]

        # The read-only transaction really is read-only.
        try:
            async with as_user(db, ADMIN, readonly=True) as connection:
                await connection.execute("update tcg.recognition_runs set source_image_sha256=source_image_sha256")
        except PGliteError as error:
            assert str(error).startswith("25006:"), error
        else:
            raise AssertionError("a write inside the read-only transaction must fail")

        # Audit: a platform admin records start and finish.
        benchmark = uid(9000)
        async with as_user(db, ADMIN, readonly=False) as connection:
            for action in (rb.AUDIT_STARTED, rb.AUDIT_FINISHED):
                await connection.fetchval("select tcg.record_recognition_benchmark_audit($1,$2,$3,$4::jsonb)",
                                          "benchmark-pg", benchmark, action,
                                          {"profile": "today", "photos_measured": 3})
        audit = await db.fetch("select actor,action,entity_type,entity_id,new_values from tcg.audit_events order by id")
        assert [(r["actor"], r["action"], r["entity_type"], str(r["entity_id"])) for r in audit] == [
            (str(ADMIN), rb.AUDIT_STARTED, "RECOGNITION_BENCHMARK", str(benchmark)),
            (str(ADMIN), rb.AUDIT_FINISHED, "RECOGNITION_BENCHMARK", str(benchmark))]

        async def refused(user, action, values, code):
            try:
                async with as_user(db, user, readonly=False) as connection:
                    await connection.fetchval("select tcg.record_recognition_benchmark_audit($1,$2,$3,$4::jsonb)",
                                              "x", benchmark, action, values)
            except PGliteError as error:
                assert str(error).startswith(code + ":"), error
            else:
                raise AssertionError(f"audit must refuse {user} {action}")

        await refused(SELLER, rb.AUDIT_STARTED, {"a": 1}, "42501")
        await refused(ADMIN, "SETTINGS_CHANGED", {"a": 1}, "22023")
        await refused(ADMIN, rb.AUDIT_STARTED, [1, 2], "22023")
        await refused(ADMIN, rb.AUDIT_STARTED, {"big": "x" * 30000}, "22023")
        # tcg_api cannot write the audit table directly.
        try:
            async with as_user(db, ADMIN, readonly=False) as connection:
                await connection.execute("""insert into tcg.audit_events(actor,action,entity_type,entity_id)
                    values('x','RECOGNITION_BENCHMARK_STARTED','RECOGNITION_BENCHMARK',$1)""", benchmark)
        except PGliteError as error:
            assert str(error).startswith("42501:"), error
        else:
            raise AssertionError("tcg_api must not insert audit rows directly")
        assert await db.fetchval("select count(*) from tcg.audit_events") == 2

        assert await snapshot(db) == before, "the benchmark must not change recognition, media or catalogue rows"
        print("recognition benchmark postgres: OK")
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
