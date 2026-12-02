"""Send an approved seller payout through Stripe (plan 16 WP-C4.3).

Approval (``stripe_connect.approve_stripe_payout``) prepares one
``tcg.stripe_payout_executions`` row with a fixed idempotency key. This module
turns that into a Stripe transfer to the seller's connected account and, only
when Stripe confirms it, writes the immutable ``PAYOUT`` ledger debit.

Safety rules:

* Off unless ``TCG_STRIPE_PAYOUT_EXECUTION_ENABLED`` is true. A live
  ``sk_live_`` key additionally needs ``TCG_STRIPE_CONNECT_LIVE_ENABLED``; the
  connected account's mode must match the key's mode.
* Stripe is never called inside an open database transaction.
* Every attempt reuses the execution's idempotency key, so a retry after a
  timeout cannot pay twice (Stripe returns the original transfer).
* On success, one transaction: execution TRANSFERRED + transfer id, ``PAYOUT``
  ledger row (-amount, AVAILABLE, ``payout:<request id>``), request PAID, audit.
* On failure: execution FAILED with the error code; the money stays in the
  seller's AVAILABLE balance and the request stays APPROVED (still reserved)
  until the founder retries or rejects it.
"""
from __future__ import annotations

import json
import logging
from typing import Any
from uuid import UUID

from fastapi import HTTPException

from .access_control import require_platform_admin
from .db import user_connection
from .settings import get_settings
from .stripe_connect_client import StripeApiError, StripeConnectClient

log = logging.getLogger(__name__)

SENT_STATES = {"TRANSFERRED", "PAYOUT_PENDING", "PAID"}
RETRYABLE_STATES = {"PREPARED", "FAILED"}


def payout_ledger_key(payout_request_id: UUID) -> str:
    return f"payout:{payout_request_id}"


def _execution_client(settings: Any) -> StripeConnectClient:
    if not settings.stripe_secret_key:
        raise HTTPException(409, "Stripe Connect is not configured")
    client = StripeConnectClient(secret_key=settings.stripe_secret_key)
    if client.key_livemode and not settings.stripe_connect_live_enabled:
        raise HTTPException(409, "Live Stripe payouts are switched off")
    return client


async def execute_payout(pool: Any, actor_user_id: UUID, request_id: str, payout_request_id: UUID, *,
                         client: StripeConnectClient | None = None) -> dict[str, Any]:
    """Transfer one approved payout. Idempotent; safe to retry."""

    settings = get_settings()
    if not settings.stripe_payout_execution_enabled:
        return {"state": "DISABLED", "message": "Stripe payout execution is switched off"}
    client = client or _execution_client(settings)

    # 1. Claim the attempt (short transaction, no network).
    async with user_connection(pool, actor_user_id, request_id) as connection:
        await require_platform_admin(connection)
        row = await connection.fetchrow(
            """
            select e.id,e.state,e.idempotency_key,e.amount_minor,e.currency,e.transfer_group,
                   e.stripe_transfer_id,e.owner_id,e.payout_request_id,e.attempt_count,
                   (e.submitted_at is not null and e.submitted_at < now() - interval '23 hours') as stale_attempt,
                   p.status as request_status,a.stripe_account_id,a.livemode as account_livemode
            from tcg.stripe_payout_executions e
            join tcg.payout_requests p on p.id=e.payout_request_id
            join tcg.stripe_connected_accounts a on a.id=e.connected_account_id
            where e.payout_request_id=$1
            for update of e
            """,
            payout_request_id,
        )
        if row is None:
            raise HTTPException(404, "Approved payout not found")
        if row["state"] in SENT_STATES:
            return {"state": row["state"], "stripe_transfer_id": row["stripe_transfer_id"], "idempotent": True}
        if row["state"] not in RETRYABLE_STATES or row["request_status"] != "APPROVED":
            raise HTTPException(409, f"Payout is {row['request_status']}/{row['state']} and cannot be sent")
        if row["attempt_count"] and row["stale_attempt"]:
            # Stripe keeps idempotency keys for about 24 hours. Past that, a
            # blind retry could create a second transfer: a person checks first.
            raise HTTPException(409, "An earlier attempt is over 23 hours old. Check the Stripe dashboard for a "
                                     "transfer in this group before retrying.")
        if bool(row["account_livemode"]) != client.key_livemode:
            raise HTTPException(409, "Seller's Stripe account mode does not match the Stripe key mode")
        await connection.execute(
            """update tcg.stripe_payout_executions
               set attempt_count=attempt_count+1,submitted_at=clock_timestamp(),last_error_code=null,
                   version=version+1,updated_at=clock_timestamp()
               where id=$1""",
            row["id"],
        )

    # 2. Ask Stripe, outside any transaction. The idempotency key makes retries safe.
    try:
        transfer = await client.create_transfer(
            account_id=row["stripe_account_id"], amount_minor=int(row["amount_minor"]),
            currency=row["currency"], transfer_group=row["transfer_group"],
            idempotency_key=row["idempotency_key"],
        )
        transfer_id = str((transfer or {}).get("id") or "")
        if not transfer_id.startswith("tr_"):
            raise StripeApiError("Stripe returned no transfer id", code="INVALID_TRANSFER_RESPONSE", retryable=True)
    except (StripeApiError, ValueError) as exc:
        code = getattr(exc, "code", None) or type(exc).__name__
        async with user_connection(pool, actor_user_id, request_id) as connection:
            await require_platform_admin(connection)
            await connection.execute(
                """update tcg.stripe_payout_executions
                   set state='FAILED',last_error_code=$2,version=version+1,updated_at=clock_timestamp()
                   where id=$1 and state in ('PREPARED','FAILED')""",
                row["id"], str(code)[:120],
            )
        log.warning("STRIPE_PAYOUT_FAILED payout_request_id=%s code=%s", payout_request_id, code)
        return {"state": "FAILED", "error_code": str(code), "retryable": bool(getattr(exc, "retryable", False))}

    # 3. Record the confirmed transfer once: execution, ledger debit, request PAID, audit.
    async with user_connection(pool, actor_user_id, request_id) as connection:
        await require_platform_admin(connection)
        await connection.execute(
            """update tcg.stripe_payout_executions
               set state='TRANSFERRED',stripe_transfer_id=$2,last_error_code=null,
                   version=version+1,updated_at=clock_timestamp()
               where id=$1 and state in ('PREPARED','FAILED')""",
            row["id"], transfer_id,
        )
        await connection.execute(
            """insert into tcg.financial_ledger_entries(owner_id,payout_request_id,entry_type,amount_minor,
                 currency,funds_status,source_key,notes)
               values($1,$2,'PAYOUT',$3,'GBP','AVAILABLE',$4,$5)
               on conflict (source_key) do nothing""",
            row["owner_id"], payout_request_id, -int(row["amount_minor"]), payout_ledger_key(payout_request_id),
            f"Paid to the seller's Stripe account ({transfer_id}).",
        )
        updated = await connection.fetchrow(
            """update tcg.payout_requests
               set status='PAID',resolved_at=clock_timestamp(),version=version+1,updated_at=clock_timestamp()
               where id=$1 and status='APPROVED'
               returning id,status,version""",
            payout_request_id,
        )
        # tcg_api may not write tcg.audit_events (its trigger already records the
        # payout_requests and ledger rows above); the named event goes to the
        # app's own audit table, in this same transaction.
        await connection.execute(
            """insert into tcg.marketplace_audit_events(owner_id,actor_user_id,action,entity_type,entity_id,
                 old_values,new_values,notes)
               values($1,$2,'STRIPE_PAYOUT_TRANSFERRED','PAYOUT_REQUEST',$3,$4::jsonb,$5::jsonb,$6)""",
            row["owner_id"], actor_user_id, payout_request_id,
            json.dumps({"status": "APPROVED", "execution_state": row["state"]}),
            json.dumps({"status": "PAID", "stripe_transfer_id": transfer_id, "amount_minor": int(row["amount_minor"]),
                        "request_id": str(request_id)}),
            f"Payout sent to the seller's Stripe account ({transfer_id}).",
        )
    return {"state": "TRANSFERRED", "stripe_transfer_id": transfer_id, "payout": dict(updated) if updated else None}
