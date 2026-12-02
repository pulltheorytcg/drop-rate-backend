"""Disposable PostgreSQL test: approved payouts are sent through Stripe once (plan 16 WP-C4).

Applies production's Stripe payout migrations on top of the order-path schema
snapshot and drives ``payout_execution.execute_payout`` with a fake Stripe
client (no network, no money). Covers: switched off, Stripe failure then retry
with the same idempotency key, success (PAYOUT ledger debit, request PAID),
re-run idempotency, two concurrent sends, test/live mode mismatch, the 23-hour
stale-attempt guard, a reversed transfer returning the money, and non-admins.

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

from app import payout_execution, stripe_connect
from app.db import _init_connection
from marketplace_audit_schema import ensure_marketplace_audit_events
from app.stripe_connect_client import StripeApiError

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
    """Stripe stand-in: one transfer per idempotency key, like the real API."""

    def __init__(self, *, livemode=False):
        self.key_livemode = livemode
        self.calls: list[dict] = []
        self.transfers: dict[str, dict] = {}
        self.fail_next: StripeApiError | None = None

    async def create_transfer(self, **kwargs):
        self.calls.append(kwargs)
        await asyncio.sleep(0.05)
        if self.fail_next:
            error, self.fail_next = self.fail_next, None
            raise error
        key = kwargs["idempotency_key"]
        if key not in self.transfers:
            self.transfers[key] = {"id": f"tr_{len(self.transfers) + 1:06d}", "amount": kwargs["amount_minor"]}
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
                             "values($1,'Founder S','FOUNDER',0,1)", founder)
            await db.execute("insert into tcg.owner_memberships(user_id,owner_id,role) values($1,$2,'PLATFORM_ADMIN')",
                             admin, founder)
            await db.execute("insert into tcg.founder_app_accounts(user_id,owner_id,founder_slot) values($1,$2,1)",
                             admin, founder)
        seller_user, seller = uuid4(), uuid4()
        await db.execute("insert into auth.users(id,email_confirmed_at) values($1,now())", seller_user)
        await db.execute("insert into tcg.owners(id,display_name,owner_type,commission_bps) "
                         "values($1,'Seller S','CONSIGNOR',1000)", seller)
        await db.execute("insert into tcg.owner_memberships(user_id,owner_id,role) values($1,$2,'OWNER')",
                         seller_user, seller)
        account = await db.fetchval(
            """insert into tcg.stripe_connected_accounts(owner_id,created_by_user_id,stripe_account_id,livemode,status,
                 details_submitted,payouts_enabled,transfers_capability_status)
               values($1,$2,'acct_TESTSELLER1',false,'READY',true,true,'ACTIVE') returning id""",
            seller, seller_user)
        await db.execute("insert into tcg.financial_ledger_entries(owner_id,entry_type,amount_minor,funds_status,"
                         "source_key) values($1,'ADJUSTMENT',1000,'AVAILABLE',$2)", seller, f"release:test:{uuid4()}")

        async def approved(amount):
            payout = await db.fetchval(
                "insert into tcg.payout_requests(owner_id,payout_code,amount_minor,status,approved_at,"
                "approved_by_user_id) values($1,$2,$3,'APPROVED',now(),$4) returning id",
                seller, f"PAY-T-{uuid4().hex[:8]}", amount, admin)
            await db.execute(
                """insert into tcg.stripe_payout_executions(payout_request_id,owner_id,connected_account_id,
                     idempotency_key,amount_minor,currency,state,transfer_group)
                   values($1,$2,$3,$4,$5,'GBP','PREPARED',$6)""",
                payout, seller, account, f"drop-rate:payout:{payout}", amount, f"PAY-{payout.hex[:8]}")
            return payout

        async def state(payout):
            return dict(await db.fetchrow(
                """select e.state,e.attempt_count,e.stripe_transfer_id,e.last_error_code,p.status as request,
                     (select count(*) from tcg.financial_ledger_entries l where l.payout_request_id=p.id
                       and l.entry_type='PAYOUT' and l.amount_minor<0) as debits
                   from tcg.stripe_payout_executions e join tcg.payout_requests p on p.id=e.payout_request_id
                   where p.id=$1""", payout))

        async def available():
            return await db.fetchval("select sum(amount_minor) from tcg.financial_ledger_entries "
                                     "where owner_id=$1 and funds_status='AVAILABLE'", seller)

        on = SimpleNamespace(stripe_payout_execution_enabled=True, stripe_connect_live_enabled=False,
                             stripe_secret_key="sk_test_placeholder", catalogue_maintenance_actor_user_id=str(admin))
        off = SimpleNamespace(**{**vars(on), "stripe_payout_execution_enabled": False})
        stripe = FakeStripe()

        # Switched off: nothing happens.
        first = await approved(600)
        payout_execution.get_settings = lambda: off
        assert (await payout_execution.execute_payout(pool, admin, "req", first, client=stripe))["state"] == "DISABLED"
        assert stripe.calls == [] and (await state(first))["state"] == "PREPARED"
        payout_execution.get_settings = lambda: on

        # Stripe fails: FAILED, money untouched, request still APPROVED (reserved).
        stripe.fail_next = StripeApiError("card declined", code="balance_insufficient", retryable=False)
        failed = await payout_execution.execute_payout(pool, admin, "req", first, client=stripe)
        assert failed == {"state": "FAILED", "error_code": "balance_insufficient", "retryable": False}, failed
        assert await state(first) == {"state": "FAILED", "attempt_count": 1, "stripe_transfer_id": None,
                                      "last_error_code": "balance_insufficient", "request": "APPROVED", "debits": 0}
        assert await available() == 1000

        # Retry succeeds with the same idempotency key.
        sent = await payout_execution.execute_payout(pool, admin, "req", first, client=stripe)
        assert sent["state"] == "TRANSFERRED" and sent["payout"]["status"] == "PAID", sent
        assert {c["idempotency_key"] for c in stripe.calls} == {f"drop-rate:payout:{first}"}
        assert stripe.calls[-1]["account_id"] == "acct_TESTSELLER1" and stripe.calls[-1]["amount_minor"] == 600
        now = await state(first)
        assert now["state"] == "TRANSFERRED" and now["request"] == "PAID" and now["debits"] == 1
        assert now["stripe_transfer_id"] == sent["stripe_transfer_id"]
        assert await available() == 400
        calls = len(stripe.calls)
        again = await payout_execution.execute_payout(pool, admin, "req", first, client=stripe)
        assert again["idempotent"] is True and len(stripe.calls) == calls and (await state(first))["debits"] == 1
        audits = await db.fetch(
            "select owner_id,actor_user_id,action,entity_type,new_values->>'stripe_transfer_id' as transfer,notes "
            "from tcg.marketplace_audit_events where entity_id=$1", first)
        assert [dict(r) for r in audits] == [{
            "owner_id": seller, "actor_user_id": admin, "action": "STRIPE_PAYOUT_TRANSFERRED",
            "entity_type": "PAYOUT_REQUEST", "transfer": sent["stripe_transfer_id"],
            "notes": f"Payout sent to the seller's Stripe account ({sent['stripe_transfer_id']})."}], audits
        print("send: off -> nothing; failure -> FAILED, money kept; retry -> one transfer, one debit, request PAID")

        # Two sends at once: one transfer, one debit.
        second = await approved(100)
        results = await asyncio.gather(
            payout_execution.execute_payout(pool, admin, "req", second, client=stripe),
            payout_execution.execute_payout(pool, admin, "req", second, client=stripe),
            return_exceptions=True)
        assert any(isinstance(r, dict) and r.get("state") in {"TRANSFERRED"} for r in results), results
        assert (await state(second))["debits"] == 1 and await available() == 300
        assert len({c["idempotency_key"] for c in stripe.calls if str(second) in c["idempotency_key"]}) == 1
        print("concurrent sends: one transfer, one debit")

        # Mode mismatch and stale attempts refuse.
        live_stripe = FakeStripe(livemode=True)
        third = await approved(50)
        try:
            await payout_execution.execute_payout(pool, admin, "req", third, client=live_stripe)
        except HTTPException as exc:
            assert exc.status_code == 409 and "mode" in str(exc.detail)
        else:
            raise AssertionError("a test-mode account must not be paid with a live key")
        assert live_stripe.calls == []
        await db.execute("update tcg.stripe_payout_executions set state='FAILED',attempt_count=1,"
                         "submitted_at=now()-interval '30 hours' where payout_request_id=$1", third)
        try:
            await payout_execution.execute_payout(pool, admin, "req", third, client=stripe)
        except HTTPException as exc:
            assert exc.status_code == 409 and "23 hours" in str(exc.detail)
        else:
            raise AssertionError("a stale attempt must not be retried blindly")
        print("refuses: live key for a test account; retries older than 23 hours")

        # A reversed transfer returns the money once.
        stripe_connect.get_settings = lambda: on
        execution = await db.fetchrow("select id,payout_request_id,owner_id,amount_minor "
                                      "from tcg.stripe_payout_executions where payout_request_id=$1", first)
        for _ in range(2):
            async with db.transaction():
                await stripe_connect._credit_reversed_payout(db, execution)
        assert await db.fetchval("select count(*) from tcg.financial_ledger_entries "
                                 "where source_key=$1", f"payout-reversal:{first}") == 1
        assert await available() == 900
        print("reversed transfer: 6.00 back in AVAILABLE once")

        # Only Drop Rate can send.
        fourth = await approved(10)
        try:
            await payout_execution.execute_payout(pool, seller_user, "req", fourth, client=stripe)
        except HTTPException as exc:
            assert exc.status_code == 403
        else:
            raise AssertionError("a seller must not be able to send payouts")
        print("Payout execution PostgreSQL: off, failure, retry, idempotency, race, mode, stale, reversal, admin passed")
    finally:
        await pool.close()
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
