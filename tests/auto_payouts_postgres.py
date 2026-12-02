"""Disposable PostgreSQL test: sellers are paid automatically after release (plan 16 automation).

Runs ``auto_payouts.run_auto_payouts`` on the order-path schema snapshot plus
production's Stripe payout migrations, with a fake Stripe client (no network,
no money). Covers: a ready seller is paid once (re-run pays nothing more); a
seller without Stripe is held and the founder told, with nothing written; a
payout above the cap waits for the founder and is not duplicated; an open
problem alert holds the payout; sending switched off leaves it approved and a
later run sends it; the kill switch; and non-admin actors.

Run in CI by .github/workflows/shopify-order-journey.yml.
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import asyncpg
from fastapi import HTTPException

from app import auto_payouts, payout_execution
from app.db import _init_connection
from marketplace_audit_schema import ensure_marketplace_audit_events

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = ROOT / "tests" / "fixtures" / "shopify_order_schema.sql"
STRIPE_MIGRATIONS = [ROOT / "database" / "migrations" / name for name in (
    "20260926180043_stripe_connect_payout_phase1.sql",
    "20260926180715_index_stripe_payout_connected_account.sql",
    "20260926181040_harden_stripe_payout_control.sql",
)]
ROLES = """
do $$ begin
  if not exists(select 1 from pg_roles where rolname='tcg_api') then create role tcg_api nologin nobypassrls; end if;
  if not exists(select 1 from pg_roles where rolname='anon') then create role anon nologin; end if;
  if not exists(select 1 from pg_roles where rolname='authenticated') then create role authenticated nologin; end if;
  if not exists(select 1 from pg_roles where rolname='service_role') then create role service_role nologin; end if;
end $$;
"""


class FakeStripe:
    key_livemode = False

    def __init__(self):
        self.calls: list[dict] = []
        self.transfers: dict[str, dict] = {}

    async def create_transfer(self, **kwargs):
        self.calls.append(kwargs)
        key = kwargs["idempotency_key"]
        if key not in self.transfers:
            self.transfers[key] = {"id": f"tr_auto{len(self.transfers) + 1:04d}"}
        return self.transfers[key]


async def main():
    dsn = os.environ["SHOPIFY_ORDER_JOURNEY_TEST_DSN"]
    url = urlsplit(dsn)
    assert url.hostname in {"127.0.0.1", "localhost"} and url.path == "/shopify_order_journey_test"
    db = await asyncpg.connect(dsn)
    pool = await asyncpg.create_pool(dsn, min_size=1, max_size=4, init=_init_connection)
    try:
        await _init_connection(db)
        if not await db.fetchval("select exists(select 1 from pg_namespace where nspname='tcg')"):
            await db.execute(SCHEMA.read_text(encoding="utf-8"))
        await db.execute(ROLES)
        if not await db.fetchval("select to_regclass('tcg.stripe_payout_executions') is not null"):
            for path in STRIPE_MIGRATIONS:
                await db.execute(path.read_text(encoding="utf-8"))
        await ensure_marketplace_audit_events(db)

        existing = await db.fetchrow("select user_id,owner_id from tcg.founder_app_accounts order by founder_slot limit 1")
        if existing:
            admin, founder = existing["user_id"], existing["owner_id"]
        else:
            admin, founder = uuid4(), uuid4()
            await db.execute("insert into auth.users(id,email_confirmed_at) values($1,now())", admin)
            await db.execute("insert into tcg.owners(id,display_name,owner_type,commission_bps,founder_slot) "
                             "values($1,'Founder A','FOUNDER',0,1)", founder)
            await db.execute("insert into tcg.owner_memberships(user_id,owner_id,role) values($1,$2,'PLATFORM_ADMIN')",
                             admin, founder)
            await db.execute("insert into tcg.founder_app_accounts(user_id,owner_id,founder_slot) values($1,$2,1)",
                             admin, founder)

        async def seller(name, available, *, stripe=True):
            user, owner = uuid4(), uuid4()
            await db.execute("insert into auth.users(id,email_confirmed_at) values($1,now())", user)
            await db.execute("insert into tcg.owners(id,display_name,owner_type,commission_bps) "
                             "values($1,$2,'CONSIGNOR',1000)", owner, name)
            await db.execute("insert into tcg.owner_memberships(user_id,owner_id,role) values($1,$2,'OWNER')",
                             user, owner)
            if stripe:
                await db.execute(
                    """insert into tcg.stripe_connected_accounts(owner_id,created_by_user_id,stripe_account_id,livemode,
                         status,details_submitted,payouts_enabled,transfers_capability_status)
                       values($1,$2,$3,false,'READY',true,true,'ACTIVE')""",
                    owner, user, f"acct_{owner.hex[:12]}")
            await db.execute("insert into tcg.financial_ledger_entries(owner_id,entry_type,amount_minor,funds_status,"
                             "source_key) values($1,'ADJUSTMENT',$2,'AVAILABLE',$3)",
                             owner, available, f"release:auto-test:{uuid4()}")
            return user, owner

        async def requests(owner):
            return [dict(r) for r in await db.fetch(
                """select p.status,p.amount_minor,p.request_origin,e.state,
                     (select count(*) from tcg.financial_ledger_entries l where l.payout_request_id=p.id
                       and l.entry_type='PAYOUT') as debits
                   from tcg.payout_requests p left join tcg.stripe_payout_executions e on e.payout_request_id=p.id
                   where p.owner_id=$1 order by p.created_at""", owner)]

        async def alert(owner, code):
            return await db.fetchval("select status from tcg.action_required_items where owner_id=$1 and dedupe_key=$2",
                                     founder, f"{code.lower()}:{owner}")

        stripe = FakeStripe()
        on = SimpleNamespace(stripe_payout_execution_enabled=True, stripe_connect_live_enabled=False,
                             stripe_secret_key="sk_test_placeholder")
        off = SimpleNamespace(**{**vars(on), "stripe_payout_execution_enabled": False})
        payout_execution.get_settings = lambda: on

        async def send_with_fake(pool_, actor, request_id, payout_id):
            return await payout_execution.execute_payout(pool_, actor, request_id, payout_id, client=stripe)

        auto_payouts.execute_payout = send_with_fake
        os.environ["TCG_AUTO_PAYOUT_MAX_MINOR"] = "25000"

        ready_user, ready = await seller("Ready seller", 1500)
        _, no_stripe = await seller("No Stripe seller", 800, stripe=False)
        _, big = await seller("Big seller", 30000)
        _, flagged = await seller("Flagged seller", 500)
        await db.execute(
            """insert into tcg.action_required_items(owner_id,category,code,severity,entity_type,entity_id,dedupe_key,
                 title,detail,recommended_action,status,metadata)
               values($1,'SHOPIFY','SELLER_BALANCE_NEGATIVE','HIGH','ORDER',$2,$3,'t','d','r','OPEN',$4::jsonb)""",
            founder, uuid4(), f"negative:{uuid4()}", f'{{"owner_id": "{flagged}"}}')

        first = await auto_payouts.run_auto_payouts(pool, admin, "auto-test-1")
        assert first["sent"] >= 1 and first["waiting_founder"] >= 1, first
        assert first["held_problem"] >= 1 and first["held_not_ready"] >= 1, first
        assert await requests(ready) == [{"status": "PAID", "amount_minor": 1500, "request_origin": "SCHEDULED",
                                          "state": "TRANSFERRED", "debits": 1}], await requests(ready)
        assert len([c for c in stripe.calls if c["amount_minor"] == 1500]) == 1
        assert [r["action"] for r in await db.fetch(
            "select action from tcg.marketplace_audit_events where owner_id=$1 and entity_type='PAYOUT_REQUEST' "
            "order by created_at", ready)] == ["STRIPE_PAYOUT_APPROVED", "STRIPE_PAYOUT_TRANSFERRED"]
        print("ready seller: £15.00 created, approved, sent and recorded once")

        assert await requests(no_stripe) == [] and await alert(no_stripe, "PAYOUT_NOT_READY") == "OPEN"
        print("seller without Stripe: nothing written, founder told")

        assert await requests(big) == [{"status": "REQUESTED", "amount_minor": 30000, "request_origin": "SCHEDULED",
                                        "state": None, "debits": 0}], await requests(big)
        assert await alert(big, "PAYOUT_WAITING_APPROVAL") == "OPEN"
        assert not [c for c in stripe.calls if c["amount_minor"] == 30000]
        print("over the £250 cap: request waits for one founder tap, nothing sent")

        assert await requests(flagged) == []
        print("open negative-balance alert: payout held")

        calls = len(stripe.calls)
        await auto_payouts.run_auto_payouts(pool, admin, "auto-test-2")
        assert len(await requests(ready)) == 1 and len(await requests(big)) == 1 and await requests(no_stripe) == []
        assert len(stripe.calls) == calls
        print("re-run: no new requests, no new transfers")

        # Sending switched off: approved and kept; a later run sends it.
        _, later = await seller("Later seller", 700)
        payout_execution.get_settings = lambda: off
        await auto_payouts.run_auto_payouts(pool, admin, "auto-test-3")
        assert [(r["status"], r["state"]) for r in await requests(later)] == [("APPROVED", "PREPARED")]
        payout_execution.get_settings = lambda: on
        await auto_payouts.run_auto_payouts(pool, admin, "auto-test-4")
        assert [(r["status"], r["state"], r["debits"]) for r in await requests(later)] == [("PAID", "TRANSFERRED", 1)]
        print("sending off: payout approved and kept; sent on the next run once switched on")

        # Once Stripe is connected the held seller is paid and the alert closes.
        await db.execute(
            """insert into tcg.stripe_connected_accounts(owner_id,created_by_user_id,stripe_account_id,livemode,
                 status,details_submitted,payouts_enabled,transfers_capability_status)
               values($1,$2,'acct_latefix0001',false,'READY',true,true,'ACTIVE')""", no_stripe, admin)
        await auto_payouts.run_auto_payouts(pool, admin, "auto-test-5")
        assert [r["status"] for r in await requests(no_stripe)] == ["PAID"]
        assert await alert(no_stripe, "PAYOUT_NOT_READY") == "RESOLVED"
        print("Stripe connected later: paid on the next run, alert resolved")

        # Kill switch and non-admins.
        _, paused = await seller("Paused seller", 400)
        os.environ["TCG_AUTO_PAYOUTS_ENABLED"] = "false"
        assert set((await auto_payouts.run_auto_payouts(pool, admin, "auto-test-6")).values()) == {0}
        assert await requests(paused) == []
        os.environ.pop("TCG_AUTO_PAYOUTS_ENABLED")
        try:
            await auto_payouts.run_auto_payouts(pool, ready_user, "auto-test-7")
        except HTTPException as exc:
            assert exc.status_code == 403
        else:
            raise AssertionError("a seller must not be able to run automatic payouts")
        assert await requests(paused) == []
        print("Automatic payouts PostgreSQL: pay once, holds, cap, retry after switch-on, kill switch, admin passed")
    finally:
        await pool.close()
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
