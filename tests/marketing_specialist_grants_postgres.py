"""Disposable PostgreSQL test: the marketing specialist writes work as ``tcg_api``
with production's exact (column-level) grants.

Why this exists (2 Dec 2026): ``has_table_privilege('tcg_api', ..., 'INSERT')``
is false for ``tcg.marketing_specialist_jobs`` and ``tcg.marketing_specialist_runs``,
so they were listed as tables the app may not insert into, and
``marketing_specialist_api.py`` was suspected of failing with 42501 in
production. It does not: the canonical migration
``20261004133308_marketing_specialists_v1.sql`` grants INSERT (and, on runs,
UPDATE) on named columns only, and ``has_table_privilege`` reports false for a
column-level grant. Read-only production check, 2 Dec 2026 (column privileges
of tcg_api, both tables empty, owner ``postgres``):

    jobs: SELECT all; INSERT id, revision, created_by, input, input_sha256;
          no UPDATE
    runs: SELECT all; INSERT job_id, revision, stage, created_by, input,
          input_sha256, prompt_version, prompt_sha256, model;
          UPDATE state, output, output_sha256, usage, finished_at

``tests/marketing_postgres_smoke.py`` already runs the store as tcg_api, but its
tables are owned by the superuser and it does not compare the grants with
production. This test:

* applies the canonical migration as a NON-superuser table owner (production's
  ``postgres`` is not a superuser) and checks the resulting privileges equal
  the production read-back above, column by column;
* runs the real ``PostgresStore`` create / claim / finish (including the
  five-minute UNKNOWN recovery UPDATE and the attention item) as ``tcg_api``
  (NOINHERIT, NOBYPASSRLS);
* replays create and claim (idempotent, no second row);
* proves the grant is narrow: inserting or updating any other column, any
  UPDATE of jobs, any DELETE, a forged actor, a non-admin, another founder's
  rows, and a non-RUNNING insert are all refused or touch nothing;
* proves a refusal rolls back the caller's whole transaction.

Run in CI by .github/workflows/marketing-specialist-grants.yml.
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import asyncpg
from fastapi import HTTPException

from app.db import _init_connection
from app.marketing_specialist_api import CreateCommand, PostgresStore
from app.marketing_specialists import Command, JobInput, digest

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "database" / "migrations" / "20261004133308_marketing_specialists_v1.sql"
DB_NAME = "marketing_grants_test"

JOBS, RUNS = "tcg.marketing_specialist_jobs", "tcg.marketing_specialist_runs"
JOB_COLUMNS = ["id", "revision", "created_by", "input", "input_sha256", "created_at"]
RUN_COLUMNS = ["id", "job_id", "revision", "stage", "created_by", "input", "input_sha256", "prompt_version",
               "prompt_sha256", "model", "state", "output", "output_sha256", "usage", "started_at", "finished_at"]
# Production read-back, 2 Dec 2026: has_column_privilege('tcg_api', table, column, priv).
PRODUCTION = {
    JOBS: {"SELECT": set(JOB_COLUMNS),
           "INSERT": {"id", "revision", "created_by", "input", "input_sha256"},
           "UPDATE": set()},
    RUNS: {"SELECT": set(RUN_COLUMNS),
           "INSERT": {"job_id", "revision", "stage", "created_by", "input", "input_sha256", "prompt_version",
                      "prompt_sha256", "model"},
           "UPDATE": {"state", "output", "output_sha256", "usage", "finished_at"}},
}

FOUNDER_A = UUID("00000000-0000-4000-8000-00000000000a")
FOUNDER_B = UUID("00000000-0000-4000-8000-00000000000b")
SELLER = UUID("00000000-0000-4000-8000-00000000000c")

FIXTURE = """
create role tcg_owner nologin nosuperuser nobypassrls;
create role tcg_api nologin nosuperuser nobypassrls noinherit;
create role anon nologin;
create role authenticated nologin;
create role service_role nologin;
create schema auth;
create table auth.users(id uuid primary key);
grant usage on schema auth to tcg_owner;
grant references on auth.users to tcg_owner;
create schema tcg authorization tcg_owner;
grant usage on schema tcg to tcg_api, anon, authenticated;
set role tcg_owner;
create table tcg.owners(id uuid primary key, display_name text, owner_type text, founder_slot int, active boolean);
create table tcg.owner_memberships(id uuid primary key, user_id uuid, owner_id uuid references tcg.owners(id),
                                   role text, active boolean, created_at timestamptz default now());
grant select on tcg.owners, tcg.owner_memberships to tcg_api;
create function tcg.current_user_id() returns uuid language sql stable set search_path = pg_catalog as
  $$select nullif(current_setting('tcg.user_id', true), '')::uuid$$;
create function tcg.is_platform_admin() returns boolean language sql stable security definer
  set search_path = pg_catalog as
  $$select exists(select 1 from tcg.owner_memberships m join tcg.owners o on o.id=m.owner_id
                  where m.user_id=tcg.current_user_id() and m.active and o.active
                    and m.role='PLATFORM_ADMIN' and o.owner_type='FOUNDER')$$;
revoke all on function tcg.current_user_id(), tcg.is_platform_admin() from public;
grant execute on function tcg.current_user_id(), tcg.is_platform_admin() to tcg_api;

-- tcg.action_required_items as production: tcg_api SELECT/INSERT/UPDATE, forced RLS, owner policy.
create table tcg.action_required_items(
  id uuid primary key default gen_random_uuid(), owner_id uuid not null references tcg.owners(id),
  category text not null, code text not null, severity text not null, entity_type text not null,
  entity_id uuid not null, dedupe_key text not null, title text not null, detail text not null,
  recommended_action text not null, status text not null, metadata jsonb not null,
  unique(owner_id, dedupe_key));
revoke all on tcg.action_required_items from public;
grant select, insert, update on tcg.action_required_items to tcg_api;
alter table tcg.action_required_items enable row level security;
alter table tcg.action_required_items force row level security;
create policy admin_access on tcg.action_required_items for all to tcg_owner using (true) with check (true);
create policy own_action_required_access on tcg.action_required_items for all to tcg_api
  using (owner_id in (select om.owner_id from tcg.owner_memberships om
                      where om.user_id = (select tcg.current_user_id()) and om.active))
  with check (owner_id in (select om.owner_id from tcg.owner_memberships om
                           where om.user_id = (select tcg.current_user_id()) and om.active));
reset role;
"""

async def expect_error(coro, code: str) -> None:
    try:
        await coro
    except asyncpg.PostgresError as exc:
        assert exc.sqlstate == code, (code, exc.sqlstate, str(exc))
        return
    raise AssertionError(f"expected SQLSTATE {code}")


async def expect_http(coro, status: int) -> None:
    try:
        await coro
    except HTTPException as exc:
        assert exc.status_code == status, (status, exc.status_code, exc.detail)
        return
    raise AssertionError(f"expected HTTP {status}")


async def privileges(conn, table: str, columns: list[str]) -> dict[str, set[str]]:
    result = {}
    for priv in ("SELECT", "INSERT", "UPDATE"):
        result[priv] = {c for c in columns
                        if await conn.fetchval("select has_column_privilege('tcg_api', $1, $2, $3)", table, c, priv)}
    return result


async def main() -> None:
    dsn = os.environ["MARKETING_GRANTS_TEST_DSN"]
    parsed = urlsplit(dsn)
    assert parsed.hostname in ("127.0.0.1", "localhost"), "disposable local database only"
    assert parsed.path == f"/{DB_NAME}", "disposable database name required"
    admin = await asyncpg.connect(dsn)
    pool = None
    try:
        assert not await admin.fetchval("select exists(select 1 from pg_namespace where nspname='tcg')")
        await admin.execute(FIXTURE)
        await admin.execute("set role tcg_owner")
        await admin.execute(MIGRATION.read_text(encoding="utf-8"))  # as the non-superuser owner
        await admin.execute("reset role")
        # Fixture rows and read-backs below use the superuser connection (it bypasses RLS);
        # every statement under test runs as tcg_api.
        for index, user in enumerate((FOUNDER_A, FOUNDER_B, SELLER), 1):
            await admin.execute("insert into auth.users values($1)", user)
            await admin.execute("insert into tcg.owners values($1,'Fixture',$2,$3,true)", user,
                                "FOUNDER" if index < 3 else "CONSIGNOR", index if index < 3 else None)
            await admin.execute("insert into tcg.owner_memberships(id,user_id,owner_id,role,active) "
                                "values($1,$1,$1,$2,true)", user, "PLATFORM_ADMIN" if index < 3 else "OWNER")
        assert await admin.fetchval(f"select pg_get_userbyid(relowner) from pg_class where oid='{RUNS}'::regclass") \
            == "tcg_owner"

        # 1. Grants are exactly production's, and has_table_privilege is false (the false positive).
        assert await privileges(admin, JOBS, JOB_COLUMNS) == PRODUCTION[JOBS]
        assert await privileges(admin, RUNS, RUN_COLUMNS) == PRODUCTION[RUNS]
        for table in (JOBS, RUNS):
            assert not await admin.fetchval("select has_table_privilege('tcg_api', $1, 'INSERT')", table)
            assert await admin.fetchval("select has_any_column_privilege('tcg_api', $1, 'INSERT')", table)
            assert not await admin.fetchval("select has_table_privilege('tcg_api', $1, 'DELETE')", table)
            assert not await admin.fetchval("select has_table_privilege('tcg_api', $1, 'TRUNCATE')", table)
            for role in ("anon", "authenticated"):
                assert not await admin.fetchval(
                    "select has_any_column_privilege($1, $2, 'SELECT,INSERT,UPDATE')", role, table), (role, table)
            assert await admin.fetchval(
                "select c.relrowsecurity and c.relforcerowsecurity from pg_class c where c.oid = $1::regclass", table)
        assert not await admin.fetchval("select has_any_column_privilege('tcg_api', $1, 'UPDATE')", JOBS)

        async def setup(connection):
            await connection.execute("set role tcg_api")

        pool = await asyncpg.create_pool(dsn, min_size=1, max_size=4, init=_init_connection, setup=setup)
        async with pool.acquire() as probe:
            assert await probe.fetchval("select current_user") == "tcg_api"
            assert not await probe.fetchval("select rolsuper or rolbypassrls from pg_roles where rolname='tcg_api'")

        store = PostgresStore(pool, FOUNDER_A, str(uuid4()))
        other = PostgresStore(pool, FOUNDER_B, str(uuid4()))

        # 2. Happy path through the real store: create (INSERT jobs) and replay.
        job_id = uuid4()
        create = CreateCommand(job_id=job_id, actor_user_id=FOUNDER_A, input=JobInput(topic="Grant test only"))
        job = await store.create(create)
        assert job["id"] == job_id and job["created_by"] == FOUNDER_A
        assert (await store.create(create))["id"] == job_id  # replay returns the same row
        await expect_http(store.create(CreateCommand(job_id=job_id, actor_user_id=FOUNDER_A,
                                                     input=JobInput(topic="Changed"))), 409)
        await expect_http(other.create(create), 409)  # another founder cannot take the job id
        assert await admin.fetchval(f"select count(*) from {JOBS}") == 1

        # 3. Claim (INSERT runs), replay, finish (UPDATE runs) and a late result.
        cmd = Command(job_id=job_id, actor_user_id=FOUNDER_A, stage="research",
                      expected_input_sha256=job["input_sha256"])
        claimed, run = await store.claim(cmd, {"topic": "fixture"}, "a" * 64, "b" * 64)
        assert claimed and run["state"] == "RUNNING" and run["created_by"] == FOUNDER_A
        claimed_again, again = await store.claim(cmd, {"topic": "fixture"}, "a" * 64, "b" * 64)
        assert not claimed_again and again["id"] == run["id"]
        # Another founder finishing A's stage touches nothing (their filter and RLS both exclude it).
        await expect_http(other.finish(cmd.model_copy(update={"actor_user_id": FOUNDER_B}), "FAILED",
                                       {"error_code": "x"}, {}), 409)
        done = await store.finish(cmd, "NEEDS_REVIEW", {"summary": "fixture"}, {"input_tokens": 1})
        assert done["state"] == "NEEDS_REVIEW" and done["finished_at"] is not None
        assert (await store.finish(cmd, "FAILED", {"error_code": "late"}, {}))["state"] == "NEEDS_REVIEW"
        assert await admin.fetchval("select count(*) from tcg.action_required_items where dedupe_key=$1",
                                    f"marketing-run:{run['id']}") == 1

        # 4. The five-minute recovery UPDATE (RUNNING -> UNKNOWN) as tcg_api.
        await admin.execute(
            f"insert into {RUNS}(job_id,revision,stage,created_by,input,input_sha256,prompt_version,prompt_sha256,"
            "model,started_at) values($1,1,'brief',$2,'{}',$3,'fixture',$4,'fixture',now()-interval '6 minutes')",
            job_id, FOUNDER_A, "c" * 64, "d" * 64)
        brief = cmd.model_copy(update={"stage": "brief"})
        claimed, recovered = await store.claim(brief, {}, "c" * 64, "d" * 64)
        assert not claimed and recovered["state"] == "UNKNOWN"
        assert recovered["output_sha256"] == digest({"error_code": "WORKER_RESULT_UNKNOWN"})
        assert await admin.fetchval("select code from tcg.action_required_items where dedupe_key=$1",
                                    f"marketing-run:{recovered['id']}") == "MARKETING_UNKNOWN"

        # 5. The grant is narrow. Each statement runs as tcg_api for founder A (admin, own rows).
        job2 = await store.create(CreateCommand(job_id=uuid4(), actor_user_id=FOUNDER_A,
                                                input=JobInput(topic="Second")))
        cmd2 = Command(job_id=job2["id"], actor_user_id=FOUNDER_A, stage="research",
                       expected_input_sha256=job2["input_sha256"])
        claimed, open_run = await store.claim(cmd2, {}, "a" * 64, "b" * 64)
        assert claimed
        refused = [
            # INSERT of a column outside the grant (even a value the policy would accept).
            (f"insert into {JOBS}(id,revision,created_by,input,input_sha256,created_at) "
             "values($1,1,$2,'{}','" + "e" * 64 + "',now())", (uuid4(), FOUNDER_A), "42501"),
            (f"insert into {RUNS}(job_id,revision,stage,created_by,input,input_sha256,prompt_version,"
             "prompt_sha256,model,state) values($1,1,'copywriting',$2,'{}','" + "e" * 64 + "','v','" + "f" * 64
             + "','m','RUNNING')", (job2["id"], FOUNDER_A), "42501"),
            (f"insert into {RUNS}(id,job_id,revision,stage,created_by,input,input_sha256,prompt_version,"
             "prompt_sha256,model) values($1,$2,1,'copywriting',$3,'{}','" + "e" * 64 + "','v','" + "f" * 64
             + "','m')", (uuid4(), job2["id"], FOUNDER_A), "42501"),
            (f"insert into {RUNS}(job_id,revision,stage,created_by,input,input_sha256,prompt_version,"
             "prompt_sha256,model,started_at) values($1,1,'copywriting',$2,'{}','" + "e" * 64 + "','v','"
             + "f" * 64 + "','m',now()-interval '1 hour')", (job2["id"], FOUNDER_A), "42501"),
            # Forged actor: the INSERT policy requires created_by = the session user.
            (f"insert into {JOBS}(id,revision,created_by,input,input_sha256) values($1,1,$2,'{{}}','"
             + "e" * 64 + "')", (uuid4(), FOUNDER_B), "42501"),
            # No UPDATE at all on jobs; UPDATE on runs only for the five result columns.
            (f"update {JOBS} set input='{{}}'::jsonb where id=$1", (job_id,), "42501"),
            (f"update {RUNS} set started_at=now()-interval '1 day' where id=$1", (open_run["id"],), "42501"),
            (f"update {RUNS} set created_by=$2 where id=$1", (open_run["id"], FOUNDER_B), "42501"),
            (f"update {RUNS} set stage='design' where id=$1", (open_run["id"],), "42501"),
            # No DELETE or TRUNCATE.
            (f"delete from {RUNS} where id=$1", (open_run["id"],), "42501"),
            (f"delete from {JOBS} where id=$1", (job_id,), "42501"),
            (f"truncate {RUNS}", (), "42501"),
            # Granted columns, but a terminal result cannot be rewritten (immutability trigger).
            (f"update {RUNS} set state='PREPARED' where id=$1", (done["id"],), "55000"),
        ]
        for statement, params, code in refused:
            async with store.connection() as conn:
                await expect_error(conn.execute(statement, *params), code)
        # A non-RUNNING insert with only granted columns is impossible (state defaults to RUNNING),
        # so the policy's state='RUNNING' check is never the only guard.

        # 6. Another founder sees and changes nothing of A's; a seller (non-admin) is refused outright.
        async with other.connection() as conn:
            assert await conn.fetchval(f"select count(*) from {RUNS}") == 0
            assert await conn.execute(
                f"update {RUNS} set state='FAILED', output='{{}}'::jsonb, output_sha256=$2, finished_at=now() "
                "where id=$1", open_run["id"], "0" * 64) == "UPDATE 0"
        await expect_http(PostgresStore(pool, SELLER, str(uuid4())).create(
            CreateCommand(job_id=uuid4(), actor_user_id=SELLER, input=JobInput(topic="x"))), 403)
        async with pool.acquire() as raw:  # bypass the app check: RLS still refuses a non-admin
            async with raw.transaction():
                await raw.execute("select set_config('tcg.user_id', $1, true)", str(SELLER))
                await expect_error(raw.execute(
                    f"insert into {JOBS}(id,revision,created_by,input,input_sha256) values($1,1,$2,'{{}}','"
                    + "e" * 64 + "')", uuid4(), SELLER), "42501")
        async with pool.acquire() as raw:  # no user at all
            await expect_error(raw.execute(
                f"insert into {JOBS}(id,revision,created_by,input,input_sha256) values($1,1,$2,'{{}}','"
                + "e" * 64 + "')", uuid4(), FOUNDER_A), "42501")

        # 7. A refusal rolls back the whole transaction, including granted writes before it.
        before = await admin.fetchval(f"select count(*) from {JOBS}")
        try:
            async with store.connection() as conn:
                await conn.execute(f"insert into {JOBS}(id,revision,created_by,input,input_sha256) "
                                   "values($1,1,$2,'{}','" + "e" * 64 + "')", uuid4(), FOUNDER_A)
                await conn.execute(f"update {JOBS} set input='{{}}'::jsonb where id=$1", job_id)
        except asyncpg.InsufficientPrivilegeError:
            pass
        else:
            raise AssertionError("UPDATE of jobs was accepted")
        assert await admin.fetchval(f"select count(*) from {JOBS}") == before

        # 8. Final state: only what the store wrote, every row owned by its session actor.
        assert await admin.fetchval(f"select count(*) from {JOBS}") == 2
        assert [r["created_by"] for r in await admin.fetch(f"select distinct created_by from {RUNS}")] == [FOUNDER_A]
        print("marketing specialist grants: production column grants match; create/claim/finish/recovery "
              "succeed as tcg_api; ungranted columns, jobs UPDATE, DELETE, forged actor, other founder, "
              "non-admin and no-user writes refused; refusal rolls back")
    finally:
        if pool is not None:
            await pool.close()
        await admin.close()


if __name__ == "__main__":
    asyncio.run(main())
