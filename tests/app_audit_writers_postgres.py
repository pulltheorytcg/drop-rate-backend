"""Disposable PostgreSQL test: the app writes its audit rows through narrow writers.

Production (2 Dec 2026): ``tcg_api`` has no INSERT on ``tcg.audit_events``;
only ``postgres`` and ``tcg_auditor`` do, RLS is forced, and the table owner
``postgres`` is not a superuser (it reaches the table through the
``admin_access`` policy). Earlier disposable tests connected as the superuser,
so a direct insert from the app passed CI and would fail in production.

This test copies those grants and policies, uses a NON-superuser owner for the
tables and functions (as production does), and calls everything as
``tcg_api``. It checks:

* a direct insert as tcg_api is refused (the bug being fixed);
* each writer records its one fixed action/entity_type with the session's user
  as actor, whatever the caller passes;
* role checks: no user, non-admin, wrong owner, inactive membership, unknown
  item, wrong payout status (approve/reject only), unknown payout;
* the transferred writer does not depend on request status (it runs after
  Stripe has moved money and must not roll the ledger record back);
* replaying the migration is safe; anon/authenticated cannot execute.

Run in CI by .github/workflows/app-audit-writers.yml.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import asyncpg

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "database" / "migrations" / "20261202200000_app_audit_writers.sql"
DB_NAME = "app_audit_writers_test"

FIXTURE = """
create role tcg_owner nologin nosuperuser nobypassrls;
create role tcg_api nologin nosuperuser nobypassrls noinherit;
create role tcg_auditor nologin;
create role anon nologin;
create role authenticated nologin;
create role service_role nologin;
create schema tcg authorization tcg_owner;
grant usage on schema tcg to tcg_api;
set role tcg_owner;

create table tcg.owners(id uuid primary key, owner_type text not null);
create table tcg.owner_memberships(user_id uuid, owner_id uuid references tcg.owners(id), active boolean, role text);
create table tcg.inventory_items(id uuid primary key, owner_id uuid not null references tcg.owners(id));
create table tcg.payout_requests(id uuid primary key, owner_id uuid not null references tcg.owners(id),
                                 status text not null);

-- tcg.audit_events exactly as production: columns, grants, forced RLS, policies.
create table tcg.audit_events(
  id bigserial primary key,
  occurred_at timestamptz not null default clock_timestamp(),
  actor text not null, request_id text, action text not null,
  entity_type text not null, entity_id uuid not null, old_values jsonb, new_values jsonb);
revoke all on tcg.audit_events from public;
grant insert on tcg.audit_events to tcg_auditor;
alter table tcg.audit_events enable row level security;
alter table tcg.audit_events force row level security;
create policy admin_access on tcg.audit_events for all to tcg_owner using (true) with check (true);
create policy audit_insert on tcg.audit_events for insert to tcg_auditor with check (true);

alter table tcg.inventory_items enable row level security;
alter table tcg.inventory_items force row level security;
create policy admin_access on tcg.inventory_items for all to tcg_owner using (true) with check (true);

create function tcg.current_user_id() returns uuid language sql stable set search_path = pg_catalog as
  $$select nullif(current_setting('tcg.user_id', true), '')::uuid$$;
create function tcg.is_platform_admin() returns boolean language sql stable security definer
  set search_path = pg_catalog as
  $$select exists(select 1 from tcg.owner_memberships m join tcg.owners o on o.id=m.owner_id
                  where m.user_id=tcg.current_user_id() and m.active and m.role='PLATFORM_ADMIN'
                    and o.owner_type='FOUNDER')$$;
-- Verbatim from production (20261128235000_seller_publication_owner_actor.sql).
create function tcg.shopify_publication_user_allowed(p_owner_id uuid, p_user_id uuid) returns boolean
  language sql stable security definer set search_path = pg_catalog as $$
    select coalesce(
       p_user_id is not null and p_owner_id is not null and tcg.current_user_id() is not null
       and p_user_id = tcg.current_user_id()
       and (tcg.is_platform_admin()
            or exists (select 1 from tcg.owner_memberships om
                       where om.user_id = p_user_id and om.owner_id = p_owner_id and om.active
                         and om.role in ('OWNER', 'PLATFORM_ADMIN'))),
       false)$$;
revoke all on function tcg.current_user_id(), tcg.is_platform_admin(),
  tcg.shopify_publication_user_allowed(uuid, uuid) from public;
grant execute on function tcg.current_user_id(), tcg.is_platform_admin(),
  tcg.shopify_publication_user_allowed(uuid, uuid) to tcg_api;
reset role;
"""


async def expect_error(coro, code: str) -> None:
    try:
        await coro
    except asyncpg.PostgresError as exc:
        assert exc.sqlstate == code, (exc.sqlstate, str(exc))
        return
    raise AssertionError(f"expected SQLSTATE {code}")


async def main() -> None:
    dsn = os.environ["APP_AUDIT_WRITERS_TEST_DSN"]
    parsed = urlsplit(dsn)
    assert parsed.hostname in ("127.0.0.1", "localhost"), "disposable local database only"
    assert parsed.path == f"/{DB_NAME}", "disposable database name required"
    admin_db = await asyncpg.connect(dsn)
    try:
        assert not await admin_db.fetchval("select exists(select 1 from pg_namespace where nspname='tcg')")
        await admin_db.execute(FIXTURE)
        migration = MIGRATION.read_text(encoding="utf-8")
        # Applied by the (non-superuser) table owner, as production's postgres is.
        await admin_db.execute("set role tcg_owner")
        await admin_db.execute(migration)
        await admin_db.execute(migration)  # replay is safe
        await admin_db.execute("reset role")

        founder, seller_a, seller_b = uuid4(), uuid4(), uuid4()
        admin, user_a, user_b, lapsed = uuid4(), uuid4(), uuid4(), uuid4()
        await admin_db.execute("insert into tcg.owners values($1,'FOUNDER'),($2,'CONSIGNOR'),($3,'CONSIGNOR')",
                               founder, seller_a, seller_b)
        await admin_db.execute(
            """insert into tcg.owner_memberships values
               ($1,$4,true,'PLATFORM_ADMIN'),($2,$5,true,'OWNER'),($3,$6,true,'OWNER'),($7,$5,false,'OWNER')""",
            admin, user_a, user_b, founder, seller_a, seller_b, lapsed)
        item_a = uuid4()
        await admin_db.execute("insert into tcg.inventory_items values($1,$2)", item_a, seller_a)
        approved, rejected, paid, requested = uuid4(), uuid4(), uuid4(), uuid4()
        for payout, status in ((approved, "APPROVED"), (rejected, "REJECTED"), (paid, "PAID"),
                               (requested, "REQUESTED")):
            await admin_db.execute("insert into tcg.payout_requests values($1,$2,$3)", payout, seller_a, status)

        api = await asyncpg.connect(dsn)
        await api.execute("set role tcg_api")

        async def as_user(user) -> None:
            await api.execute("select set_config('tcg.user_id',$1,false)", str(user) if user else "")

        async def audit_rows():
            return await admin_db.fetch(
                "select actor,request_id,action,entity_type,entity_id,old_values,new_values "
                "from tcg.audit_events order by id")

        # 1. The bug: a direct insert as tcg_api is refused by the missing table grant.
        await as_user(admin)
        await expect_error(api.execute(
            """insert into tcg.audit_events(actor,request_id,action,entity_type,entity_id)
               values($1,'req','STRIPE_PAYOUT_TRANSFERRED','PAYOUT_REQUEST',$2)""", str(admin), paid), "42501")
        assert not await api.fetchval("select has_table_privilege('tcg_api','tcg.audit_events','INSERT')")

        old = json.dumps({"status": "APPROVED"})
        new = json.dumps({"status": "PAID", "stripe_transfer_id": "tr_1"})

        # 2. Transferred: admin, any status, actor from the session.
        await api.execute("select tcg.record_stripe_payout_transferred_audit($1,$2,$3::jsonb,$4::jsonb)",
                          "req-t", paid, old, new)
        await api.execute("select tcg.record_stripe_payout_transferred_audit($1,$2,$3::jsonb,$4::jsonb)",
                          "req-t2", requested, old, new)  # status is deliberately not checked
        await expect_error(api.execute(
            "select tcg.record_stripe_payout_transferred_audit($1,$2,null,null)", "x", uuid4()), "P0002")

        # 3. Approved / rejected: admin and the matching status only.
        await api.execute("select tcg.record_stripe_payout_approved_audit($1,$2,$3::jsonb,$4::jsonb)",
                          "req-a", approved, json.dumps({"status": "REQUESTED"}), json.dumps({"status": "APPROVED"}))
        await expect_error(api.execute(
            "select tcg.record_stripe_payout_approved_audit($1,$2,null,null)", "x", requested), "55000")
        await api.execute("select tcg.record_stripe_payout_rejected_audit($1,$2,null,$3::jsonb)",
                          "req-r", rejected, json.dumps({"status": "REJECTED", "reason": "test"}))
        await expect_error(api.execute(
            "select tcg.record_stripe_payout_rejected_audit($1,$2,null,null)", "x", approved), "55000")

        # 4. Non-admins and anonymous sessions cannot write payout audits.
        for user in (user_a, lapsed, None):
            await as_user(user)
            for fn in ("approved", "rejected", "transferred"):
                await expect_error(api.execute(
                    f"select tcg.record_stripe_payout_{fn}_audit($1,$2,null,null)", "x", approved), "42501")

        # 5. Orphan draft: the item owner's active member or the admin; owner read from the item.
        draft = json.dumps({"shopify_product_gid": "gid://shopify/Product/9", "status": "DRAFT"})
        await as_user(user_a)
        await api.execute("select tcg.record_shopify_orphan_draft_deleted_audit($1,$2,$3::jsonb)",
                          "req-o", item_a, draft)
        await as_user(admin)
        await api.execute("select tcg.record_shopify_orphan_draft_deleted_audit($1,$2,$3::jsonb)",
                          "req-o2", item_a, draft)
        await as_user(user_b)  # another seller
        await expect_error(api.execute(
            "select tcg.record_shopify_orphan_draft_deleted_audit($1,$2,$3::jsonb)", "x", item_a, draft), "42501")
        await as_user(lapsed)  # inactive membership of the right owner
        await expect_error(api.execute(
            "select tcg.record_shopify_orphan_draft_deleted_audit($1,$2,$3::jsonb)", "x", item_a, draft), "42501")
        await as_user(None)
        await expect_error(api.execute(
            "select tcg.record_shopify_orphan_draft_deleted_audit($1,$2,$3::jsonb)", "x", item_a, draft), "42501")
        await as_user(user_a)
        await expect_error(api.execute(
            "select tcg.record_shopify_orphan_draft_deleted_audit($1,$2,$3::jsonb)", "x", uuid4(), draft), "P0002")

        # 6. Exactly the successful calls were recorded, each with its fixed action and the session actor.
        rows = [dict(r) for r in await audit_rows()]
        assert [(r["actor"], r["request_id"], r["action"], r["entity_type"], r["entity_id"]) for r in rows] == [
            (str(admin), "req-t", "STRIPE_PAYOUT_TRANSFERRED", "PAYOUT_REQUEST", paid),
            (str(admin), "req-t2", "STRIPE_PAYOUT_TRANSFERRED", "PAYOUT_REQUEST", requested),
            (str(admin), "req-a", "STRIPE_PAYOUT_APPROVED", "PAYOUT_REQUEST", approved),
            (str(admin), "req-r", "STRIPE_PAYOUT_REJECTED", "PAYOUT_REQUEST", rejected),
            (str(user_a), "req-o", "SHOPIFY_ORPHAN_DRAFT_DELETED", "INVENTORY_ITEM", item_a),
            (str(admin), "req-o2", "SHOPIFY_ORPHAN_DRAFT_DELETED", "INVENTORY_ITEM", item_a),
        ]
        assert json.loads(rows[0]["new_values"]) == {"status": "PAID", "stripe_transfer_id": "tr_1"}
        assert rows[4]["new_values"] is None and json.loads(rows[4]["old_values"])["status"] == "DRAFT"

        # 7. A refusal inside the caller's transaction rolls back only that transaction (fail closed).
        await as_user(user_a)
        before = await admin_db.fetchval("select count(*) from tcg.audit_events")
        try:
            async with api.transaction():
                await api.execute("select tcg.record_shopify_orphan_draft_deleted_audit($1,$2,null)", "ok", item_a)
                await api.execute("select tcg.record_stripe_payout_approved_audit($1,$2,null,null)", "no", approved)
        except asyncpg.PostgresError as exc:
            assert exc.sqlstate == "42501"
        else:
            raise AssertionError("non-admin approval audit was accepted")
        assert await admin_db.fetchval("select count(*) from tcg.audit_events") == before

        # 8. Execute is granted to tcg_api only; still no table privileges beyond production's.
        for role in ("anon", "authenticated", "service_role", "public"):
            for signature in ("record_shopify_orphan_draft_deleted_audit(text,uuid,jsonb)",
                              "record_stripe_payout_approved_audit(text,uuid,jsonb,jsonb)",
                              "record_stripe_payout_rejected_audit(text,uuid,jsonb,jsonb)",
                              "record_stripe_payout_transferred_audit(text,uuid,jsonb,jsonb)"):
                if role == "public":
                    acl = await admin_db.fetchval(
                        "select coalesce(array_to_string(proacl::text[], ' '), '') from pg_proc "
                        "where oid=$1::regprocedure", f"tcg.{signature}")
                    assert not any(entry.startswith("=") for entry in acl.split()), (signature, acl)
                else:
                    assert not await admin_db.fetchval(
                        "select has_function_privilege($1,$2,'EXECUTE')", role, f"tcg.{signature}"), (role, signature)
                assert await admin_db.fetchval(
                    "select has_function_privilege('tcg_api',$1,'EXECUTE')", f"tcg.{signature}")
        assert not await admin_db.fetchval(
            "select has_table_privilege('tcg_api','tcg.audit_events','INSERT,UPDATE,DELETE,SELECT')")
        await api.close()
        print("app audit writers: all checks passed")
    finally:
        await admin_db.close()


if __name__ == "__main__":
    asyncio.run(main())
