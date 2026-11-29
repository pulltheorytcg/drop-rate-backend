"""Disposable PostgreSQL test of tcg.order_item_fulfilments (plan 16 WP-C1/C2).

Applies the real migration on top of production's order-path schema snapshot
(tests/fixtures/shopify_order_schema.sql) with production's owner RLS, then,
connected as the API role ``tcg_api``:

* a seller records "posted" for their own sold card, and cannot for another seller's;
* a seller sees only their own posting records;
* only Drop Rate (platform admin) can record delivery, once;
* owner, order item and who posted never change; rows cannot be deleted;
* delivery cannot be before posting; a founder delivery needs a reason;
* every change is audited with the acting user.

Run in CI by .github/workflows/shopify-order-journey.yml.
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import asyncpg

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = ROOT / "tests" / "fixtures" / "shopify_order_schema.sql"
MIGRATION = ROOT / "database" / "migrations" / "20261129100000_order_item_fulfilments.sql"
TRACKING_MIGRATION = ROOT / "database" / "migrations" / "20261129120000_order_item_tracking_events.sql"

ROLES_AND_OWNER_RLS = """
do $$ begin
  if not exists(select 1 from pg_roles where rolname='tcg_api') then create role tcg_api nologin nobypassrls; end if;
  if not exists(select 1 from pg_roles where rolname='anon') then create role anon nologin; end if;
  if not exists(select 1 from pg_roles where rolname='authenticated') then create role authenticated nologin; end if;
end $$;
grant usage on schema tcg to tcg_api;
grant select on tcg.owners, tcg.owner_memberships, tcg.founder_app_accounts to tcg_api;
grant execute on function tcg.current_user_id(), tcg.is_platform_admin() to tcg_api;
alter table tcg.owners enable row level security;
alter table tcg.owner_memberships enable row level security;
do $$ begin
  if not exists(select 1 from pg_policies where schemaname='tcg' and tablename='owner_memberships'
                and policyname='membership_read') then
    create policy membership_read on tcg.owner_memberships for select to tcg_api
      using ((user_id = tcg.current_user_id()) and active);
  end if;
  if not exists(select 1 from pg_policies where schemaname='tcg' and tablename='owners'
                and policyname='owner_read') then
    create policy owner_read on tcg.owners for select to tcg_api
      using (active and (tcg.is_platform_admin() or exists (
        select 1 from tcg.owner_memberships m
        where m.owner_id = owners.id and m.user_id = tcg.current_user_id() and m.active)));
  end if;
end $$;
"""


async def expect(coro, sqlstate):
    try:
        await coro
    except asyncpg.PostgresError as exc:
        assert exc.sqlstate == sqlstate, (exc.sqlstate, str(exc))
        return
    raise AssertionError(f"expected SQLSTATE {sqlstate}")


async def main():
    dsn = os.environ["SHOPIFY_ORDER_JOURNEY_TEST_DSN"]
    url = urlsplit(dsn)
    assert url.hostname in {"127.0.0.1", "localhost"} and url.path == "/shopify_order_journey_test"
    db = await asyncpg.connect(dsn)
    try:
        if not await db.fetchval("select exists(select 1 from pg_namespace where nspname='tcg')"):
            await db.execute(SCHEMA.read_text(encoding="utf-8"))
        await db.execute(ROLES_AND_OWNER_RLS)
        await db.execute(MIGRATION.read_text(encoding="utf-8"))
        await db.execute(TRACKING_MIGRATION.read_text(encoding="utf-8"))

        admin, user_a, user_b = uuid4(), uuid4(), uuid4()
        founder, seller_a, seller_b = uuid4(), uuid4(), uuid4()
        await db.execute("insert into auth.users(id,email_confirmed_at) values($1,now()),($2,now()),($3,now())",
                         admin, user_a, user_b)
        slot = await db.fetchval("select coalesce(max(founder_slot),0)+1 from tcg.owners")
        await db.execute("insert into tcg.owners(id,display_name,owner_type,commission_bps,founder_slot) "
                         "values($1,'Founder P','FOUNDER',0,$2)", founder, slot)
        await db.execute("insert into tcg.owners(id,display_name,owner_type,commission_bps) "
                         "values($1,'Seller PA','CONSIGNOR',1000),($2,'Seller PB','CONSIGNOR',1000)",
                         seller_a, seller_b)
        await db.execute("insert into tcg.owner_memberships(user_id,owner_id,role) "
                         "values($1,$2,'PLATFORM_ADMIN'),($3,$4,'OWNER'),($5,$6,'OWNER')",
                         admin, founder, user_a, seller_a, user_b, seller_b)
        await db.execute("insert into tcg.founder_app_accounts(user_id,owner_id,founder_slot) values($1,$2,$3)",
                         admin, founder, slot)
        order = await db.fetchval("insert into tcg.orders(source,source_reference) values('SHOPIFY',$1) returning id",
                                  str(9_000_000 + slot))
        item_a = await db.fetchval(
            "insert into tcg.order_items(order_id,inventory_id,owner_id,sale_price_minor,sold_at) "
            "values($1,$2,$3,450,now()) returning id", order, uuid4(), seller_a)
        item_b = await db.fetchval(
            "insert into tcg.order_items(order_id,inventory_id,owner_id,sale_price_minor,sold_at) "
            "values($1,$2,$3,450,now()) returning id", order, uuid4(), seller_b)

        api = await asyncpg.connect(dsn)
        try:
            await api.execute("set role tcg_api")

            async def as_user(user):
                await api.execute("select set_config('tcg.user_id',$1,false)", str(user) if user else "")

            insert = """insert into tcg.order_item_fulfilments(order_item_id,owner_id,who_posted,tracking_number,
                          tracking_source,posted_at,created_by_user_id)
                        values($1,$2,'SELF',$3,'SELLER',now()-interval '1 day',$4)"""

            # Seller A posts their own card; cannot post (or claim) seller B's.
            await as_user(user_a)
            await api.execute(insert, item_a, seller_a, "AB123456789GB", user_a)
            await expect(api.execute(insert, item_b, seller_b, "AB123456780GB", user_a), "42501")
            # ...nor claim seller B's sale under seller A's own name.
            await expect(api.execute(insert, item_b, seller_a, "AB123456780GB", user_a), "42501")
            # Seller A cannot record delivery: not on insert, not on update.
            await expect(api.execute(
                "update tcg.order_item_fulfilments set delivered_at=now(),delivered_source='CARRIER' "
                "where order_item_id=$1", item_a), "42501")
            # Owner / poster never change.
            await expect(api.execute(
                "update tcg.order_item_fulfilments set who_posted='DROP_RATE' where order_item_id=$1", item_a), "55000")
            # Tracking can be updated by the owner while undelivered (app restricts to once).
            await api.execute("update tcg.order_item_fulfilments set carrier='Royal Mail' where order_item_id=$1", item_a)
            # No deletes for the API role.
            await expect(api.execute("delete from tcg.order_item_fulfilments where order_item_id=$1", item_a), "42501")

            # Seller B sees nothing of A's; posts their own with delivery attempted -> refused.
            await as_user(user_b)
            assert await api.fetchval("select count(*) from tcg.order_item_fulfilments") == 0
            await expect(api.execute(
                """insert into tcg.order_item_fulfilments(order_item_id,owner_id,who_posted,posted_at,
                     delivered_at,delivered_source,created_by_user_id)
                   values($1,$2,'SELF',now()-interval '2 days',now(),'CARRIER',$3)""",
                item_b, seller_b, user_b), "42501")
            await api.execute(insert, item_b, seller_b, "CD123456789GB", user_b)

            # The founder sees both and records delivery once, with a reason for a hand-entered one.
            await as_user(admin)
            assert await api.fetchval("select count(*) from tcg.order_item_fulfilments") == 2
            await expect(api.execute(
                "update tcg.order_item_fulfilments set delivered_at=now(),delivered_source='FOUNDER' "
                "where order_item_id=$1", item_a), "23514")  # reason required
            await expect(api.execute(
                "update tcg.order_item_fulfilments set delivered_at=now()-interval '3 days',delivered_source='CARRIER' "
                "where order_item_id=$1", item_a), "23514")  # before posted
            await api.execute(
                "update tcg.order_item_fulfilments set delivered_at=now(),delivered_source='FOUNDER',"
                "delivered_reason='Buyer confirmed by email',delivered_by_user_id=$2 where order_item_id=$1",
                item_a, admin)
            await expect(api.execute(
                "update tcg.order_item_fulfilments set delivered_at=now()+interval '1 hour' where order_item_id=$1",
                item_a), "55000")  # delivery is set once

            # Tracking timeline: only Drop Rate records it; sellers read their own.
            event = """insert into tcg.order_item_tracking_events(order_item_id,owner_id,shopify_event_gid,status,happened_at)
                       values($1,$2,$3,'IN_TRANSIT',now())"""
            await api.execute(event, item_a, seller_a, "gid://shopify/FulfillmentEvent/1")
            await api.execute("update tcg.order_item_fulfilments set carrier_status='IN_TRANSIT',carrier_status_at=now() "
                              "where order_item_id=$1", item_a)
            await as_user(user_a)
            await expect(api.execute(event, item_a, seller_a, "gid://shopify/FulfillmentEvent/2"), "42501")
            await expect(api.execute("update tcg.order_item_fulfilments set carrier_status='DELIVERED' "
                                     "where order_item_id=$1", item_a), "42501")
            assert await api.fetchval("select count(*) from tcg.order_item_tracking_events") == 1
            await expect(api.execute("delete from tcg.order_item_tracking_events"), "42501")
            await as_user(user_b)
            assert await api.fetchval("select count(*) from tcg.order_item_tracking_events") == 0
            await as_user(admin)

            # Founder HQ "Orders & delivery": the real query on the production order-path schema.
            # (The snapshot carries no grants for the order tables, so it runs as the owner role;
            # the route itself is mounted behind require_platform_admin_request.)
            from app import order_status
            rows = await db.fetch(order_status.ADMIN_ORDERS_SQL, 100, 0, list(order_status.PROBLEM_CODES), "ALL",
                                  sorted(order_status.CARRIER_PROBLEM_STATUSES))
            by_item = {r["order_item_id"]: r for r in rows}
            assert {item_a, item_b} <= set(by_item), rows
            events = await order_status.tracking_events(api, [item_a, item_b])
            view_a = order_status.admin_order_row(dict(by_item[item_a]), events.get(item_a))
            view_b = order_status.admin_order_row(dict(by_item[item_b]), events.get(item_b))
            assert view_a["seller_name"] == "Seller PA" and view_a["delivery"]["stage"] == "DELIVERED"
            assert view_a["money"]["stage"] == "HELD" and view_a["can_mark_delivered"] is False
            assert [e["label"] for e in view_a["timeline"]] == ["In transit"]
            assert view_b["delivery"]["stage"] == "POSTED" and view_b["can_mark_delivered"] is True
            for view in ("OPEN", "TO_POST", "PROBLEMS"):
                await db.fetch(order_status.ADMIN_ORDERS_SQL, 100, 0, list(order_status.PROBLEM_CODES), view,
                               sorted(order_status.CARRIER_PROBLEM_STATUSES))
            # The seller screen's timeline read goes through RLS: seller B sees none of A's scans.
            await as_user(user_b)
            assert await order_status.tracking_events(api, [item_a, item_b]) == {}
            await as_user(user_a)
            assert set(await order_status.tracking_events(api, [item_a, item_b])) == {item_a}
            await as_user(admin)
            print("orders overview: every seller with delivery, money and timeline; scans own-only for sellers")

            # Every change audited with the acting user.
            actors = {r["actor"] for r in await db.fetch(
                "select actor from tcg.audit_events where entity_type='order_item_fulfilments'")}
            assert {str(user_a), str(user_b), str(admin)} <= actors, actors
        finally:
            await api.close()
        print("Order posting PostgreSQL: own-only posting, founder-only delivery once, immutable owner, "
              "no deletes, date and reason checks, audit passed")
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
