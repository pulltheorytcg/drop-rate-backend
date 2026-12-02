from __future__ import annotations

import hashlib
import hmac
from pathlib import Path

import pytest
from fastapi import HTTPException

from app.stripe_connect import (
    _account_snapshot,
    _owner_portal_url,
    _readiness_blockers,
    verify_stripe_signature,
)


ROOT = Path(__file__).resolve().parents[1]
STRIPE_SOURCE = ROOT / "backend" / "app" / "stripe_connect.py"
CLIENT_SOURCE = ROOT / "backend" / "app" / "stripe_connect_client.py"
MIGRATION_SOURCE = ROOT / "database" / "migrations" / "20260926180043_stripe_connect_payout_phase1.sql"
HARDEN_MIGRATION = ROOT / "database" / "migrations" / "20260926181040_harden_stripe_payout_control.sql"
FINANCE_UI = ROOT / "backend" / "app" / "static" / "founder-finance.js"
SELFTEST_SOURCE = ROOT / "backend" / "scripts" / "stripe_sandbox_selftest.py"


def test_ready_account_requires_active_transfers_and_no_verification_blockers() -> None:
    snapshot = _account_snapshot({
        "id": "acct_test123",
        "livemode": False,
        "country": "GB",
        "details_submitted": True,
        "charges_enabled": False,
        "payouts_enabled": True,
        "capabilities": {"transfers": "active"},
        "requirements": {
            "currently_due": [],
            "eventually_due": [],
            "past_due": [],
            "disabled_reason": None,
        },
    })
    assert snapshot["status"] == "READY"
    assert snapshot["transfers_capability_status"] == "ACTIVE"
    assert snapshot["payouts_enabled"] is True
    assert _readiness_blockers(snapshot) == []


def test_incomplete_kyc_is_action_required() -> None:
    snapshot = _account_snapshot({
        "id": "acct_test123",
        "livemode": False,
        "details_submitted": True,
        "payouts_enabled": False,
        "capabilities": {"transfers": "pending"},
        "requirements": {
            "currently_due": ["individual.verification.document"],
            "past_due": [],
        },
    })
    blockers = _readiness_blockers(snapshot)
    assert snapshot["status"] == "RESTRICTED"
    assert "PAYOUTS_DISABLED" in blockers
    assert "TRANSFERS_NOT_ACTIVE" in blockers
    assert "VERIFICATION_CURRENTLY_DUE" in blockers


def test_stripe_signature_verification_accepts_valid_v1_signature() -> None:
    payload = b'{"id":"evt_test123","type":"account.updated"}'
    timestamp = 1_800_000_000
    secret = "whsec_test_secret"
    signed = str(timestamp).encode("ascii") + b"." + payload
    signature = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    verify_stripe_signature(
        payload,
        f"t={timestamp},v1={signature}",
        secret,
        now=timestamp,
    )


def test_stripe_signature_verification_rejects_stale_or_invalid_signatures() -> None:
    payload = b"{}"
    with pytest.raises(HTTPException):
        verify_stripe_signature(
            payload,
            "t=100,v1=deadbeef",
            "whsec_test_secret",
            now=1000,
        )


def test_connect_client_uses_accounts_v2_recipient_for_payout_only_accounts() -> None:
    source = CLIENT_SOURCE.read_text()
    assert 'STRIPE_API_V2_BASE = "https://api.stripe.com/v2/core"' in source
    assert 'STRIPE_API_V2_VERSION = "2026-07-29.dahlia"' in source
    assert '"recipient"' in source
    assert '"stripe_transfers"' in source
    assert '"requested": True' in source
    assert '"contact_email": safe_email' in source
    assert '"dashboard": "express"' in source
    assert '"fees_collector": "application"' in source
    assert '"losses_collector": "application"' in source
    assert "card_payments" not in source
    assert '"collection_options[fields]": "eventually_due"' in source


def test_payout_approval_is_preparation_only_and_idempotent() -> None:
    source = STRIPE_SOURCE.read_text()
    assert "'PREPARED'" in source
    assert 'f"drop-rate:payout:{payout[\'id\']}"' in source
    assert "stripe_payout_execution_enabled" not in source[source.index('@router.post("/payouts/{payout_id}/approve")'):source.index('@router.post("/payouts/{payout_id}/reject")')]
    assert "/transfers" not in source
    assert "/payouts" not in CLIENT_SOURCE.read_text()


def test_payout_approval_blocks_unreconciled_external_sales() -> None:
    source = STRIPE_SOURCE.read_text()
    assert "UNRECONCILED_EXTERNAL_SALES" in source
    assert "OWNER_BALANCE_SHORTFALL" in source
    assert "PAYOUTS_DISABLED" in source
    assert "TRANSFERS_NOT_ACTIVE" in source


def _approval_block(source: str) -> str:
    # The checks live in approve_payout_request, shared by the founder's
    # Approve button and the automatic payout job (plan 16 automation).
    start = source.index("async def approve_payout_request(")
    return source[start:source.index('@router.post("/payouts/{payout_id}/reject")')]


def test_payout_approval_rechecks_owner_active_state_under_lock() -> None:
    source = STRIPE_SOURCE.read_text()
    block = _approval_block(source)
    # tcg_api may only SELECT tcg.owners, so no row lock there: the shared
    # advisory lock (also taken by request_payout and auto payouts) serialises.
    assert "lock_owner_payout_balance(connection, payout[\"owner_id\"])" in block
    assert block.index("lock_owner_payout_balance(") < block.index("select active from tcg.owners where id=$1")
    assert "from tcg.owners where id=$1 for update" not in block
    assert 'blockers.append("OWNER_INACTIVE")' in block


def test_webhook_events_are_hash_only_and_idempotent() -> None:
    migration = MIGRATION_SOURCE.read_text()
    source = STRIPE_SOURCE.read_text()
    assert "payload_sha256" in migration
    assert "stripe_event_id text not null unique" in migration
    assert "on conflict (stripe_event_id) do nothing" in source
    assert "attempt_count=attempt_count+1" in source
    assert "replayed with a different payload" in source
    assert "await request.body()" in source
    assert "payload_hash = hashlib.sha256(raw).hexdigest()" in source


def test_stripe_payout_execution_identity_is_immutable() -> None:
    migration = MIGRATION_SOURCE.read_text()
    harden = HARDEN_MIGRATION.read_text()
    assert "protect_stripe_payout_execution_identity" in migration
    assert "Stripe payout execution identity is immutable" in migration
    assert "idempotency_key text not null unique" in migration
    assert "validate_stripe_payout_execution_consistency" in harden
    assert "does not match payout request owner or amount" in harden


def test_founder_hq_surfaces_connect_readiness_and_approval_queue() -> None:
    source = FINANCE_UI.read_text()
    assert "Stripe Connect" in source
    assert "Payout account" in source
    assert "Approval queue" in source
    assert "/api/v1/stripe/connect/status" in source
    assert "/api/v1/stripe/payouts/queue" in source
    assert "Founder approval and Stripe readiness are required" in source


def test_approved_payout_retry_is_idempotent_before_version_check() -> None:
    source = STRIPE_SOURCE.read_text()
    block = _approval_block(source)
    assert block.index('payout["status"] == "APPROVED"') < block.index('payout["version"] != version')


def test_stripe_client_supports_read_only_platform_probe_and_v2_cleanup() -> None:
    source = CLIENT_SOURCE.read_text()
    assert 'return await self._request("GET", "/account")' in source
    assert 'f"/accounts/{account_id}/close"' in source
    assert '{"applied_configurations": ["recipient"]}' in source


def test_stripe_sandbox_selftest_refuses_live_key_and_cleans_up() -> None:
    source = SELFTEST_SOURCE.read_text()
    assert "TCG_STRIPE_SANDBOX_SELFTEST" in source
    assert "client.key_livemode" in source
    assert "refuses to run with a live secret key" in source
    assert "create_express_account" in source
    assert "recipient_configuration_applied" in source
    assert "create_account_link" in source
    assert "retrieve_account" in source
    assert "close_recipient_account" in source
    assert '"stripe_sandbox_selftest": "PASS"' in source
    assert '"stripe_sandbox_cleanup": "PASS" if cleanup_ok else "SKIPPED"' in source
    assert "asyncpg" not in source


def test_new_connect_account_is_v2_created_then_v1_read_back_for_readiness() -> None:
    source = STRIPE_SOURCE.read_text()
    start = source.index("async def create_or_sync_stripe_account")
    end = source.index('@router.post("/connect/onboarding-link")', start)
    block = source[start:end]
    create = block.index("created_account = await client.create_express_account(")
    readback = block.index("account = await client.retrieve_account(account_id)")
    snapshot = block.index("snapshot = _account_snapshot(account)")
    assert create < readback < snapshot
    assert 'display_name=str(owner["display_name"])' in block
    assert "contact_email=user.email" in block
    assert "Authenticated account email is required for Stripe onboarding" in block


def test_sandbox_recipient_uses_nonproduction_contact_email() -> None:
    source = SELFTEST_SOURCE.read_text()
    assert 'contact_email="sandbox-consignor@example.com"' in source

OWNER_PORTAL_UI = ROOT / "backend" / "app" / "static" / "owner-portal.js"
OWNER_PORTAL_HTML = ROOT / "backend" / "app" / "static" / "owner.html"


def test_owner_portal_stripe_return_url_uses_trusted_configured_origin() -> None:
    assert (
        _owner_portal_url("https://drop-rate.example.com/founder-return?ignored=yes")
        == "https://drop-rate.example.com/owner"
    )
    with pytest.raises(HTTPException):
        _owner_portal_url("http://drop-rate.example.com/founder-return")


def test_owner_stripe_onboarding_returns_to_restricted_portal() -> None:
    source = STRIPE_SOURCE.read_text()
    start = source.index('@router.post("/connect/onboarding-link")')
    end = source.index('@router.post("/connect/sync")', start)
    block = source[start:end]

    assert 'if owner["role"] == "OWNER":' in block
    assert "refresh_url = _owner_portal_url(return_url)" in block
    assert "return_url = _owner_portal_url(return_url)" in block
    assert "request.base_url" not in block


def test_owner_portal_exposes_only_connect_self_service_not_payout_approval() -> None:
    js = OWNER_PORTAL_UI.read_text()
    html = OWNER_PORTAL_HTML.read_text()

    for path in (
        "/api/v1/stripe/connect/status",
        "/api/v1/stripe/connect/account",
        "/api/v1/stripe/connect/onboarding-link",
        "/api/v1/stripe/connect/sync",
    ):
        assert path in js

    for forbidden in (
        "/api/v1/stripe/payouts/queue",
        "/approve",
        "/reject",
        "Approval queue",
        "Automatic execution",
    ):
        assert forbidden not in js
        assert forbidden not in html


def test_owner_stripe_ui_does_not_collect_bank_or_identity_data_itself() -> None:
    html = OWNER_PORTAL_HTML.read_text()

    for forbidden in (
        "Account number",
        "Sort code",
        "National Insurance",
        "Passport",
        "Date of birth",
        "Bank details",
    ):
        assert forbidden not in html

    assert "Stripe handles identity verification and bank payout details." in html



# --- Payout audit rows go to tcg.marketplace_audit_events (2 Dec 2026) -------
# tcg_api has no privilege on tcg.audit_events, so the old direct inserts would
# have been refused in production and rolled back approval, rejection and
# sending. These drive the real functions with a recording connection.

import json as _json
from contextlib import asynccontextmanager as _acm
from types import SimpleNamespace as _NS
from uuid import uuid4 as _uuid4

from app import payout_execution as _payout_execution
from app import stripe_connect as _stripe_connect

_SELLER, _FOUNDER_OWNER, _FOUNDER_USER, _PAYOUT = _uuid4(), _uuid4(), _uuid4(), _uuid4()


class _RecordingConnection:
    def __init__(self, payout_status="REQUESTED"):
        self.payout = {"id": _PAYOUT, "owner_id": _SELLER, "status": payout_status, "version": 3,
                       "amount_minor": 500, "currency": "GBP", "payout_code": "PAY-T-1"}
        self.executed: list[tuple[str, tuple]] = []

    def audits(self):
        return [(sql, args) for sql, args in self.executed if "marketplace_audit_events" in sql]

    async def fetchrow(self, sql, *args):
        self.executed.append((sql, args))
        if "from tcg.payout_requests where id=$1 for update" in sql:
            return self.payout
        if "from tcg.owners where id=$1" in sql:
            return {"active": True}
        if "from tcg.stripe_connected_accounts" in sql:
            return {"id": _uuid4(), "status": "READY", "transfers_capability_status": "ACTIVE",
                    "payouts_enabled": True, "requirements_currently_due": [], "requirements_past_due": []}
        if "insert into tcg.stripe_payout_executions" in sql:
            return {"state": "PREPARED", "payout_request_id": _PAYOUT}
        if "update tcg.payout_requests" in sql:
            status = "APPROVED" if "APPROVED" in sql.split("where")[0] else (
                "REJECTED" if "REJECTED" in sql else "PAID")
            return {**self.payout, "status": status, "version": 4}
        raise AssertionError(sql)

    async def fetchval(self, sql, *args):
        self.executed.append((sql, args))
        if "financial_ledger_entries" in sql:
            return 500  # available
        return 0  # reserved by other requests / unreconciled sales

    async def execute(self, sql, *args):
        assert "insert into tcg.audit_events" not in sql, "tcg_api may not write tcg.audit_events"
        self.executed.append((sql, args))
        return "OK"

    def transaction(self):
        @_acm
        async def tx():
            yield
        return tx()


def _assert_payout_audit(audit, *, action, actor, old, new_subset):
    sql, (owner_id, actor_user_id, entity_id, old_json, new_json, notes) = audit
    assert f"'{action}'" in sql and "'PAYOUT_REQUEST'" in sql
    assert owner_id == _SELLER and actor_user_id == actor and entity_id == _PAYOUT
    assert _json.loads(old_json) == old
    assert new_subset.items() <= _json.loads(new_json).items()
    assert isinstance(notes, str) and notes


@pytest.mark.asyncio
async def test_approval_writes_its_audit_row_to_marketplace_audit_events() -> None:
    connection = _RecordingConnection()
    result = await _stripe_connect.approve_payout_request(
        connection, payout_id=_PAYOUT, version=3, approver_user_id=_FOUNDER_USER,
        approver_owner_id=_FOUNDER_OWNER, request_id="req-approve")
    assert result["idempotent"] is False and result["payout"]["status"] == "APPROVED"
    (audit,) = connection.audits()
    _assert_payout_audit(audit, action="STRIPE_PAYOUT_APPROVED", actor=_FOUNDER_USER,
                         old={"status": "REQUESTED", "version": 3},
                         new_subset={"status": "APPROVED", "approved_by_owner_id": str(_FOUNDER_OWNER),
                                     "execution_state": "PREPARED", "request_id": "req-approve"})
    sqls = [sql for sql, _ in connection.executed]
    lock = next(i for i, sql in enumerate(sqls) if "pg_advisory_xact_lock" in sql)
    assert lock < next(i for i, sql in enumerate(sqls) if "from tcg.owners where id=$1" in sql)
    assert connection.executed[lock][1] == (f"owner-payout-balance:{_SELLER}",)


@pytest.mark.asyncio
async def test_rejection_writes_its_audit_row_to_marketplace_audit_events(monkeypatch) -> None:
    connection = _RecordingConnection()

    @_acm
    async def user_connection(pool, user_id, request_id):
        assert user_id == _FOUNDER_USER
        yield connection

    async def operator(request, user):
        return {"id": _FOUNDER_OWNER}

    async def admin(conn):
        return None

    monkeypatch.setattr(_stripe_connect, "user_connection", user_connection)
    monkeypatch.setattr(_stripe_connect, "_require_founder_operator", operator)
    monkeypatch.setattr(_stripe_connect, "require_platform_admin", admin)
    request = _NS(app=_NS(state=_NS(db_pool=object())), state=_NS(request_id="req-reject"))
    result = await _stripe_connect.reject_stripe_payout(
        _PAYOUT, _stripe_connect.PayoutReview(version=3, reason="Duplicate request"), request,
        _NS(user_id=_FOUNDER_USER))
    assert result["payout"]["status"] == "REJECTED"
    (audit,) = connection.audits()
    _assert_payout_audit(audit, action="STRIPE_PAYOUT_REJECTED", actor=_FOUNDER_USER,
                         old={"status": "REQUESTED", "version": 3},
                         new_subset={"status": "REJECTED", "reason": "Duplicate request",
                                     "rejected_by_owner_id": str(_FOUNDER_OWNER), "request_id": "req-reject"})


@pytest.mark.asyncio
async def test_sent_payout_writes_its_audit_row_in_the_recording_transaction(monkeypatch) -> None:
    connection = _RecordingConnection(payout_status="APPROVED")
    claim = {"id": _uuid4(), "state": "PREPARED", "idempotency_key": f"drop-rate:payout:{_PAYOUT}",
             "amount_minor": 500, "currency": "GBP", "transfer_group": "PAY-T-1", "stripe_transfer_id": None,
             "owner_id": _SELLER, "payout_request_id": _PAYOUT, "attempt_count": 0, "stale_attempt": False,
             "request_status": "APPROVED", "stripe_account_id": "acct_T", "account_livemode": False}
    original_fetchrow = connection.fetchrow

    async def fetchrow(sql, *args):
        if "from tcg.stripe_payout_executions e" in sql:
            connection.executed.append((sql, args))
            return claim
        return await original_fetchrow(sql, *args)

    connection.fetchrow = fetchrow
    transactions: list[list[str]] = []

    @_acm
    async def user_connection(pool, user_id, request_id):
        assert user_id == _FOUNDER_USER
        start = len(connection.executed)
        yield connection
        transactions.append([sql for sql, _ in connection.executed[start:]])

    async def admin(conn):
        return None

    class Stripe:
        key_livemode = False

        async def create_transfer(self, **kwargs):
            return {"id": "tr_000001"}

    monkeypatch.setattr(_payout_execution, "user_connection", user_connection)
    monkeypatch.setattr(_payout_execution, "require_platform_admin", admin)
    monkeypatch.setattr(_payout_execution, "get_settings", lambda: _NS(stripe_payout_execution_enabled=True))
    sent = await _payout_execution.execute_payout(object(), _FOUNDER_USER, "req-send", _PAYOUT, client=Stripe())
    assert sent["state"] == "TRANSFERRED" and sent["stripe_transfer_id"] == "tr_000001"
    (audit,) = connection.audits()
    _assert_payout_audit(audit, action="STRIPE_PAYOUT_TRANSFERRED", actor=_FOUNDER_USER,
                         old={"status": "APPROVED", "execution_state": "PREPARED"},
                         new_subset={"status": "PAID", "stripe_transfer_id": "tr_000001", "amount_minor": 500,
                                     "request_id": "req-send"})
    # Same transaction as the ledger debit and the PAID status.
    recording = transactions[-1]
    assert any("insert into tcg.financial_ledger_entries" in sql for sql in recording)
    assert any("set status='PAID'" in sql for sql in recording)
    assert "marketplace_audit_events" in recording[-1]
