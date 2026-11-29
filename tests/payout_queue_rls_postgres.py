"""Disposable PostgreSQL test: the founder payout queue is only visible with the founder's identity set.

Plan 16 WP-C4.2. ``stripe_payout_queue`` / ``approve_stripe_payout`` /
``reject_stripe_payout`` used a pool connection without ``tcg.user_id``. With
production's RLS (copied below from pg_policies, 29 Nov 2026) the API role
``tcg_api`` then sees no owners and therefore no payout requests. This test
proves that, and that the founder's identity (what ``user_connection`` sets)
shows every request while a seller sees only their own.

Run in CI by .github/workflows/shopify-order-journey.yml (after the order
journey, which loads tests/fixtures/shopify_order_schema.sql into the same database).
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import asyncpg

SCHEMA = Path(__file__).resolve().parent / "fixtures" / "shopify_order_schema.sql"

PAYOUT_SCHEMA = """
create table if not exists tcg.payout_requests (
  id uuid default gen_random_uuid() not null primary key,
  owner_id uuid not null,
  payout_code text not null,
  amount_minor bigint not null check (amount_minor > 0),
  currency text default 'GBP' not null check (currency = 'GBP'),
  status text default 'REQUESTED' not null
    check (status in ('REQUESTED','APPROVED','PAID','REJECTED','CANCELLED')),
  requested_at timestamptz default now() not null,
  version integer default 1 not null,
  unique (owner_id, payout_code)
);
do $$ begin
  if not exists(select 1 from pg_roles where rolname='tcg_api') then
    create role tcg_api nologin nobypassrls; end if;
end $$;
grant usage on schema tcg to tcg_api;
grant select on tcg.owners, tcg.owner_memberships, tcg.founder_app_accounts to tcg_api;
grant select, insert, update on tcg.payout_requests to tcg_api;
grant execute on function tcg.current_user_id(), tcg.is_platform_admin() to tcg_api;
alter table tcg.owners enable row level security;
alter table tcg.owner_memberships enable row level security;
alter table tcg.payout_requests enable row level security;
-- Production policies for tcg_api (pg_policies, 29 Nov 2026).
create policy membership_read on tcg.owner_memberships for select to tcg_api
  using ((user_id = tcg.current_user_id()) and active);
create policy owner_read on tcg.owners for select to tcg_api
  using (active and (tcg.is_platform_admin() or exists (
    select 1 from tcg.owner_memberships m
    where m.owner_id = owners.id and m.user_id = tcg.current_user_id() and m.active)));
create policy own_records on tcg.payout_requests for all to tcg_api
  using (owner_id in (select owners.id from tcg.owners))
  with check (owner_id in (select owners.id from tcg.owners));
"""


async def main():
    dsn = os.environ["SHOPIFY_ORDER_JOURNEY_TEST_DSN"]
    url = urlsplit(dsn)
    assert url.hostname in {"127.0.0.1", "localhost"} and url.path == "/shopify_order_journey_test"
    db = await asyncpg.connect(dsn)
    try:
        if not await db.fetchval("select exists(select 1 from pg_namespace where nspname='tcg')"):
            await db.execute(SCHEMA.read_text(encoding="utf-8"))
        await db.execute(PAYOUT_SCHEMA)
        admin, seller_user, other_user = uuid4(), uuid4(), uuid4()
        founder, seller, other = uuid4(), uuid4(), uuid4()
        await db.execute("insert into auth.users(id,email_confirmed_at) values($1,now()),($2,now()),($3,now())",
                         admin, seller_user, other_user)
        slot = await db.fetchval("select coalesce(max(founder_slot),0)+1 from tcg.owners")
        await db.execute("insert into tcg.owners(id,display_name,owner_type,commission_bps,founder_slot) "
                         "values($1,'Founder Q','FOUNDER',0,$2)", founder, slot)
        await db.execute("insert into tcg.owners(id,display_name,owner_type,commission_bps) "
                         "values($1,'Seller Q','CONSIGNOR',1000),($2,'Seller R','CONSIGNOR',1000)", seller, other)
        await db.execute("insert into tcg.owner_memberships(user_id,owner_id,role) "
                         "values($1,$2,'PLATFORM_ADMIN'),($3,$4,'OWNER'),($5,$6,'OWNER')",
                         admin, founder, seller_user, seller, other_user, other)
        await db.execute("insert into tcg.founder_app_accounts(user_id,owner_id,founder_slot) values($1,$2,$3)",
                         admin, founder, slot)
        await db.execute("insert into tcg.payout_requests(owner_id,payout_code,amount_minor) "
                         "values($1,'PAY-Q1',1500),($2,'PAY-R1',2500)", seller, other)

        api = await asyncpg.connect(dsn)
        try:
            await api.execute("set role tcg_api")
            queue = "select payout_code from tcg.payout_requests order by payout_code"

            # Before the fix: a pool connection with no tcg.user_id sees nothing.
            assert await api.fetch(queue) == []
            # After the fix: user_connection sets the founder's id, transaction-locally.
            async with api.transaction():
                await api.execute("select set_config('tcg.user_id',$1,true)", str(admin))
                assert await api.fetchval("select tcg.is_platform_admin()")
                assert [r[0] for r in await api.fetch(queue)] == ["PAY-Q1", "PAY-R1"]
                # Approve/reject lock the row; the founder can.
                assert await api.fetchval(
                    "select payout_code from tcg.payout_requests where payout_code='PAY-R1' for update") == "PAY-R1"
            # A seller sees only their own request.
            async with api.transaction():
                await api.execute("select set_config('tcg.user_id',$1,true)", str(seller_user))
                assert [r[0] for r in await api.fetch(queue)] == ["PAY-Q1"]
            # The setting does not leak past the transaction.
            assert await api.fetch(queue) == []
        finally:
            await api.close()
        print("Payout queue RLS PostgreSQL: no identity -> empty; founder -> all; seller -> own only")
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
