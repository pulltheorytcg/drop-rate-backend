"""Explicit CI-only PostgreSQL integration smoke for the daily social plan; refuses nonlocal/nonempty databases.

Applies the exact marketing-specialists migration and the daily-plan audit migration to a disposable
database (foundational owner, inventory and Shopify-link tables are fixtures), then runs the real
PostgresPlanStore as tcg_api: stock selection, plan idempotency, an eight-way race with real session
locks, the research call allowance, audit rows and non-admin denial.
"""
from __future__ import annotations

import asyncio
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import asyncpg
from fastapi import HTTPException

from app import social_daily_plan as plan
from app.db import _init_connection

ROOT = Path(__file__).resolve().parents[1]
F1 = UUID('00000000-0000-4000-8000-000000000001')
F2 = UUID('00000000-0000-4000-8000-000000000002')
SELLER = UUID('00000000-0000-4000-8000-000000000003')
NOW = datetime.now(timezone.utc)
TODAY = plan.london_today(NOW)


async def install(admin):
    await admin.execute('''
        -- Roles are cluster-wide; in CI the marketing smoke may already have made them.
        do $$ begin
          if not exists(select 1 from pg_roles where rolname='tcg_api') then create role tcg_api nologin nobypassrls; end if;
          if not exists(select 1 from pg_roles where rolname='anon') then create role anon nologin; end if;
          if not exists(select 1 from pg_roles where rolname='authenticated') then create role authenticated nologin; end if;
        end $$;
        create schema auth;
        create table auth.users(id uuid primary key);
        create schema tcg;
        create table tcg.owners(id uuid primary key, display_name text, owner_type text, founder_slot int, active boolean,
                                commission_bps int default 0);
        create table tcg.owner_memberships(id uuid primary key, user_id uuid, owner_id uuid, role text, active boolean,
                                           created_at timestamptz default now());
        create function tcg.current_user_id() returns uuid language sql stable as
          $$ select nullif(current_setting('tcg.user_id',true),'')::uuid $$;
        create function tcg.is_platform_admin() returns boolean language sql stable as
          $$ select exists(select 1 from tcg.owner_memberships m join tcg.owners o on o.id=m.owner_id
               where m.user_id=tcg.current_user_id() and m.active and o.active and m.role='PLATFORM_ADMIN' and o.owner_type='FOUNDER') $$;
        create table tcg.catalogue_products(id uuid primary key, product_type text, game text, name text, set_name text,
            card_number text, variant text, rarity text, language text);
        create table tcg.inventory_items(id uuid primary key, owner_id uuid references tcg.owners(id),
            catalogue_id uuid references tcg.catalogue_products(id), inventory_code text, status text, sale_intent text,
            identity_confirmed boolean, language text, condition text, grading_company text, grade text,
            store_price_minor bigint);
        create table tcg.shopify_inventory_links(id uuid primary key default gen_random_uuid(),
            inventory_id uuid unique references tcg.inventory_items(id), owner_id uuid references tcg.owners(id),
            shopify_product_gid text not null, sync_state text not null, test_mode boolean not null,
            synced_price_minor bigint not null, linked_at timestamptz not null, sold_at timestamptz);
        -- As production (migrations/007 and 20261202220000), before this part's migration.
        create table tcg.marketplace_audit_events (
          id uuid primary key default gen_random_uuid(),
          owner_id uuid not null references tcg.owners(id),
          actor_user_id uuid not null, action text not null,
          entity_type text not null constraint marketplace_audit_events_entity_type_check
            check (entity_type in ('LISTING','MEMBERSHIP','RESERVATION','EBAY_INVENTORY_LINK','RECOGNITION_BENCHMARK')),
          entity_id uuid not null, old_values jsonb, new_values jsonb, notes text not null default '',
          created_at timestamptz not null default clock_timestamp());
        alter table tcg.marketplace_audit_events enable row level security;
        alter table tcg.marketplace_audit_events force row level security;
        revoke all on table tcg.marketplace_audit_events from public, anon, authenticated;
        grant select,insert on table tcg.marketplace_audit_events to tcg_api;
        create policy marketplace_audit_owner_read on tcg.marketplace_audit_events for select to tcg_api
          using (owner_id in (select id from tcg.owners));
        create policy marketplace_audit_owner_insert on tcg.marketplace_audit_events for insert to tcg_api
          with check (owner_id in (select id from tcg.owners) and actor_user_id = tcg.current_user_id());
        grant usage on schema tcg to tcg_api,anon,authenticated;
        grant select on tcg.owners,tcg.owner_memberships,tcg.catalogue_products,tcg.inventory_items,
          tcg.shopify_inventory_links to tcg_api;
    ''')
    for index, actor in enumerate((F1, F2, SELLER), 1):
        await admin.execute('insert into auth.users values($1)', actor)
        await admin.execute('insert into tcg.owners(id,display_name,owner_type,founder_slot,active) values($1,$2,$3,$4,true)',
                            actor, 'Fixture', 'FOUNDER' if index < 3 else 'CONSIGNOR', index if index < 3 else None)
        await admin.execute('insert into tcg.owner_memberships(id,user_id,owner_id,role,active) values($1,$1,$1,$2,true)',
                            actor, 'PLATFORM_ADMIN' if index < 3 else 'OWNER')

    async def item(n, owner=F1, *, status='APPROVED', language='Japanese', state='PUBLISHED', test=False,
                   sold=None, age_hours=2, synced=1250):
        catalogue, inventory = uuid4(), uuid4()
        await admin.execute('insert into tcg.catalogue_products values($1,$2,$3,$4,$5,$6,$7,$8,$9)', catalogue, 'CARD',
                            'One Piece', f'Card {n}', 'OP-09', f'OP09-{n:03d}', '', 'SR', 'Japanese')
        await admin.execute('insert into tcg.inventory_items values($1,$2,$3,$4,$5,$6,true,$7,$8,null,null,1250)',
                            inventory, owner, catalogue, f'DR-{n}', status, 'FOR_SALE', language, 'Near Mint')
        await admin.execute('insert into tcg.shopify_inventory_links(inventory_id,owner_id,shopify_product_gid,sync_state,test_mode,synced_price_minor,linked_at,sold_at) values($1,$2,$3,$4,$5,$6,$7,$8)',
                            inventory, owner, f'gid://shopify/Product/{n}', state, test, synced, NOW - timedelta(hours=age_hours), sold)

    await item(1)                                   # eligible
    await item(2, sold=NOW)                         # sold
    await item(3, state='DRAFT')                    # not published
    await item(4, test=True)                        # test listing
    await item(5, SELLER)                           # seller-held
    await item(6, language='English')               # wrong language: SQL passes it, code drops it
    await item(7, age_hours=24 * 10)                # not new
    await item(8, status='SOLD')                    # item sold
    await item(9, synced=999)                       # price not confirmed: code drops it


async def main():
    dsn = os.environ['SOCIAL_PLAN_TEST_DSN']
    parsed = urlsplit(dsn)
    assert parsed.hostname in {'127.0.0.1', 'localhost'} and parsed.path == '/social_plan_test'
    admin = await asyncpg.connect(dsn)
    await _init_connection(admin)
    assert await admin.fetchval('select current_database()') == 'social_plan_test'
    assert not await admin.fetchval("select exists(select 1 from pg_namespace where nspname='tcg')")
    await install(admin)
    await admin.execute((ROOT / 'database/migrations/20261004133308_marketing_specialists_v1.sql').read_text())
    async with admin.transaction():
        await admin.execute((ROOT / 'database/migrations/20261225120000_social_daily_plan_audit.sql').read_text())

    async def setup(connection):
        await connection.execute('set role tcg_api')

    pool = await asyncpg.create_pool(dsn, min_size=2, max_size=12, init=_init_connection, setup=setup)
    try:
        store = plan.PostgresPlanStore(pool, F1, str(uuid4()))
        rows = await store.new_stock_rows(NOW - timedelta(days=plan.NEW_STOCK_DAYS))
        assert sorted(r['inventory_code'] for r in rows) == ['DR-1', 'DR-6', 'DR-9'], rows
        address = {r['shopify_product_gid']: f"https://droprate.co.uk/products/{r['inventory_code'].lower()}" for r in rows}
        built = plan.new_in_stock(rows, address, plan.Recent(), now=NOW)
        assert [str(e.url) for e in built.evidence] == ['https://droprate.co.uk/products/dr-1']
        assert built.dropped == {'LANGUAGE_MISMATCH': 1, 'PRICE_NOT_CONFIRMED': 1}
        assert await store.games() == ['One Piece']

        # Plan for the next Monday on or after today (rota: new in stock), eight at once.
        monday = TODAY + timedelta(days=(7 - TODAY.weekday()) % 7)
        reads = []

        async def addresses(gids):
            reads.append(gids)
            await asyncio.sleep(0.2)
            return address

        results = await asyncio.gather(*(plan.plan_day(plan.PostgresPlanStore(pool, F1, str(uuid4())), actor_user_id=F1,
                                                       plan_date=monday, now=NOW, addresses=addresses) for _ in range(8)))
        planned = [r for r in results if r['state'] == 'PLANNED']
        assert {r['state'] for r in results} <= {'PLANNED', 'IN_PROGRESS'}, results
        assert sum(not r['replayed'] for r in planned) == 1 and len(reads) == 1
        job_id = plan.plan_job_id(F1, monday)
        assert await admin.fetchval('select count(*) from tcg.marketing_specialist_jobs') == 1
        job = await admin.fetchrow('select * from tcg.marketing_specialist_jobs where id=$1', job_id)
        assert job['input']['post_type'] == 'new_in_stock' and len(job['input']['card_refs']) == 1
        again = await plan.plan_day(store, actor_user_id=F1, plan_date=monday, now=NOW, addresses=addresses)
        assert again['replayed'] and again['expected_input_sha256'] == job['input_sha256'] and len(reads) == 1
        audit = await admin.fetch('select action,entity_type,entity_id,actor_user_id,new_values from tcg.marketplace_audit_events')
        assert [(a['action'], a['entity_type'], a['entity_id']) for a in audit] == [('SOCIAL_PLAN_CREATED', 'SOCIAL_DAILY_PLAN', job_id)]
        assert audit[0]['new_values']['rota_post_type'] == 'new_in_stock'
        record = await store.plan_record(job_id)
        assert record['post_type'] == 'new_in_stock'

        # The research allowance is counted from audit rows, per actor and UTC day.
        assert await store.record_research(job_id, monday, 'release_radar', 2)
        assert await store.record_research(job_id, monday, 'release_radar', 2)
        assert not await store.record_research(job_id, monday, 'release_radar', 2)
        other = plan.PostgresPlanStore(pool, F2, str(uuid4()))
        assert await other.record_research(plan.plan_job_id(F2, monday), monday, 'release_radar', 2)
        await store.finish_research(job_id, {'state': 'READY', 'sources': 2})
        # A second founder cannot see or reuse the first founder's plan job.
        assert await other.existing_job(job_id) is None
        assert await other.recent_job_inputs() == []
        assert len(await store.recent_job_inputs()) == 1

        # The audit insert is append-only for tcg_api and cannot name another actor.
        async with pool.acquire() as connection:
            async with connection.transaction():
                await connection.execute("select set_config('tcg.user_id',$1,true)", str(F1))
                try:
                    await connection.execute(plan.AUDIT_SQL, F1, F2, 'SOCIAL_PLAN_CREATED', plan.AUDIT_ENTITY, job_id, '{}')
                    raise AssertionError('Audit row for another actor was accepted')
                except asyncpg.InsufficientPrivilegeError:
                    pass
        async with pool.acquire() as connection:
            try:
                await connection.execute('delete from tcg.marketplace_audit_events')
                raise AssertionError('Audit delete was accepted')
            except asyncpg.InsufficientPrivilegeError:
                pass

        # Not a platform admin: refused before any read.
        try:
            await plan.PostgresPlanStore(pool, SELLER, str(uuid4())).existing_job(job_id)
            raise AssertionError('Non-admin was accepted')
        except HTTPException as exc:
            assert exc.status_code == 403

        # Daily job allowance shared with the marketing specialists.
        for n in range(9):
            await admin.execute("insert into tcg.marketing_specialist_jobs(id,revision,created_by,input,input_sha256) values($1,1,$2,'{\"topic\":\"x\"}'::jsonb,$3)",
                                uuid4(), F1, 'a' * 64)
        saturday = TODAY + timedelta(days=(5 - TODAY.weekday()) % 7)
        full = await plan.plan_day(store, actor_user_id=F1, plan_date=saturday, now=NOW, addresses=addresses)
        assert full['state'] == 'BLOCKED' and full['reason'] == 'MARKETING_DAILY_JOB_LIMIT', full
    finally:
        await pool.close()
        await admin.close()
    print('social daily plan PostgreSQL smoke passed')


if __name__ == '__main__':
    asyncio.run(main())
