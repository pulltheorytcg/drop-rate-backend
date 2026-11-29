"""Build the real Drop Rate schema on a disposable PostgreSQL by replaying every migration.

Most ``*_postgres.py`` gates hand-build the few tables they need. Money and
order journeys touch dozens of tables, triggers and RLS policies, so a stub
schema would test the stub. This helper instead applies every file in
``database/migrations`` in filename order (the canonical order; the Supabase
staging script only renames early timestamps for production history) on top
of the small part of Supabase the migrations rely on: the ``tcg_api`` /
``anon`` / ``authenticated`` / ``service_role`` roles and ``auth.users``.

Run directly to check that the full migration history replays:

    FULL_SCHEMA_TEST_DSN=postgresql://...:5432/full_schema_test \
      PYTHONPATH=backend python tests/postgres_full_schema.py
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from urllib.parse import urlsplit

import asyncpg

ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS = ROOT / "database" / "migrations"

SUPABASE_SHIM = """
do $$ begin
  if not exists(select 1 from pg_roles where rolname='tcg_api') then
    create role tcg_api nologin nosuperuser nobypassrls; end if;
  if not exists(select 1 from pg_roles where rolname='anon') then create role anon nologin; end if;
  if not exists(select 1 from pg_roles where rolname='authenticated') then create role authenticated nologin; end if;
  if not exists(select 1 from pg_roles where rolname='service_role') then create role service_role nologin; end if;
end $$;
create extension if not exists pgcrypto;
create extension if not exists "uuid-ossp";
create schema auth;
create table auth.users(
  id uuid primary key,
  email text,
  phone text,
  email_confirmed_at timestamptz,
  last_sign_in_at timestamptz,
  banned_until timestamptz,
  deleted_at timestamptz,
  is_anonymous boolean not null default false,
  raw_user_meta_data jsonb not null default '{}'::jsonb,
  raw_app_meta_data jsonb not null default '{}'::jsonb,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);
"""


def assert_disposable(dsn: str, database: str) -> None:
    parsed = urlsplit(dsn)
    if parsed.hostname not in {"127.0.0.1", "localhost"} or parsed.path != f"/{database}":
        raise SystemExit(f"Refusing to build a schema outside a local disposable database named {database}")


def migration_files() -> list[Path]:
    files = sorted(MIGRATIONS.glob("*.sql"))
    if not files:
        raise RuntimeError("No migrations found")
    return files


async def build_full_schema(db: asyncpg.Connection) -> int:
    """Apply the shim and every migration; return how many migrations ran."""

    if await db.fetchval("select exists(select 1 from pg_namespace where nspname='tcg')"):
        raise RuntimeError("Database already has a tcg schema; use a fresh disposable database")
    await db.execute(SUPABASE_SHIM)
    files = migration_files()
    for path in files:
        try:
            await db.execute(path.read_text(encoding="utf-8"))
        except asyncpg.PostgresError as exc:
            raise RuntimeError(
                f"Migration {path.name} failed: {exc.sqlstate} {type(exc).__name__}: {exc}") from exc
    return len(files)


async def main() -> None:
    dsn = os.environ["FULL_SCHEMA_TEST_DSN"]
    assert_disposable(dsn, "full_schema_test")
    db = await asyncpg.connect(dsn)
    try:
        count = await build_full_schema(db)
        tables = await db.fetchval("select count(*) from pg_tables where schemaname='tcg'")
        no_rls = await db.fetch(
            "select tablename from pg_tables where schemaname='tcg' and not rowsecurity order by 1")
        print(f"Full schema: {count} migrations replayed, {tables} tcg tables")
        if no_rls:
            print("tcg tables without RLS:", ", ".join(r["tablename"] for r in no_rls))
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
