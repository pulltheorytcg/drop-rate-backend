from __future__ import annotations

import asyncio
import json
import os
from typing import Any
from uuid import uuid4

from app.settings import get_settings
from app.stripe_connect_client import (
    StripeApiError,
    StripeConnectClient,
    sandbox_available_balance_payment_method,
)


TRANSFER_MINOR = 9000
FUNDING_MINOR = 10000
CURRENCY = "gbp"
# Stripe's balance can trail a confirmed payment by a moment: look again a few times.
BALANCE_CHECKS = 5
BALANCE_WAIT_SECONDS = 2.0


def _enabled() -> bool:
    return os.getenv("TCG_STRIPE_SANDBOX_TRANSFER_SELFTEST", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _recipient_account_id() -> str:
    return os.getenv("TCG_STRIPE_SANDBOX_RECIPIENT_ACCOUNT_ID", "").strip()


def _amounts_by_currency(balance: dict[str, Any], kind: str) -> dict[str, int]:
    """{currency: amount} for one part of a Stripe balance (available, pending)."""

    entries = balance.get(kind)
    amounts: dict[str, int] = {}
    if not isinstance(entries, list):
        return amounts
    for item in entries:
        if isinstance(item, dict) and item.get("currency"):
            code = str(item["currency"]).lower()
            amounts[code] = amounts.get(code, 0) + int(item.get("amount") or 0)
    return amounts


def _balance_summary(balance: dict[str, Any]) -> str:
    return (
        f"available={_amounts_by_currency(balance, 'available')} "
        f"pending={_amounts_by_currency(balance, 'pending')}"
    )


def _funding_summary(payment_intent: dict[str, Any]) -> str:
    """Where the funding went: the charge's balance transaction, if Stripe gave one."""

    charge = payment_intent.get("latest_charge")
    transaction = charge.get("balance_transaction") if isinstance(charge, dict) else None
    if not isinstance(transaction, dict):
        return "balance_transaction=unknown"
    return (
        "balance_transaction="
        f"status:{transaction.get('status')} currency:{transaction.get('currency')} "
        f"amount:{transaction.get('amount')} net:{transaction.get('net')} "
        f"available_on:{transaction.get('available_on')}"
    )


def _available_minor(balance: dict[str, Any], currency: str) -> int:
    available = balance.get("available")
    if not isinstance(available, list):
        return 0
    for item in available:
        if not isinstance(item, dict):
            continue
        if str(item.get("currency") or "").lower() == currency.lower():
            return int(item.get("amount") or 0)
    return 0


async def _run() -> None:
    if not _enabled():
        print(json.dumps({"stripe_transfer_sandbox_selftest": "SKIPPED"}))
        return

    settings = get_settings()
    secret_key = (settings.stripe_secret_key or "").strip()
    if not secret_key.startswith("sk_test_"):
        raise RuntimeError(
            "Stripe transfer sandbox self-test refuses to run without a Stripe test key"
        )
    if settings.stripe_connect_live_enabled:
        raise RuntimeError("Stripe live Connect must stay disabled during sandbox transfer test")
    if settings.stripe_payout_execution_enabled:
        raise RuntimeError(
            "Production payout execution must stay disabled during sandbox transfer test"
        )

    account_id = _recipient_account_id()
    if not account_id.startswith("acct_"):
        raise RuntimeError(
            "TCG_STRIPE_SANDBOX_RECIPIENT_ACCOUNT_ID must reference an onboarded test recipient"
        )

    client = StripeConnectClient(secret_key=secret_key)
    platform = await client.retrieve_platform_account()
    platform_country = str(platform.get("country") or "").upper()
    funding_method = sandbox_available_balance_payment_method(platform_country)
    account = await client.retrieve_account(account_id)
    capabilities = account.get("capabilities")
    transfers_status = ""
    if isinstance(capabilities, dict):
        transfers_status = str(capabilities.get("transfers") or "").lower()
    if transfers_status != "active":
        requirements = account.get("requirements")
        due: list[str] = []
        if isinstance(requirements, dict):
            raw_due = requirements.get("currently_due")
            if isinstance(raw_due, list):
                due = [str(value) for value in raw_due]
        raise RuntimeError(
            "Stripe sandbox recipient is not transfer-ready: "
            f"transfers={transfers_status or 'unknown'} currently_due={due}"
        )
    if not bool(account.get("payouts_enabled")):
        raise RuntimeError("Stripe sandbox recipient does not have payouts enabled")

    marker = uuid4().hex
    funding_key = f"drop-rate:sandbox-funding:{marker}"
    transfer_key = f"drop-rate:sandbox-transfer:{marker}"
    reversal_key = f"drop-rate:sandbox-reversal:{marker}"
    refund_key = f"drop-rate:sandbox-refund:{marker}"
    transfer_group = f"DR_SANDBOX_{marker[:20].upper()}"

    payment_intent_id: str | None = None
    transfer_id: str | None = None
    reversal_done = False
    refund_done = False

    before = await client.retrieve_balance()
    before_available = _available_minor(before, CURRENCY)

    try:
        funding = await client.create_test_available_balance_payment_intent(
            amount_minor=FUNDING_MINOR,
            currency=CURRENCY,
            idempotency_key=funding_key,
            payment_method=funding_method,
        )
        funding_id = str(funding.get("id") or "").strip()
        if not funding_id.startswith("pi_"):
            raise RuntimeError("Stripe sandbox funding did not return a valid PaymentIntent")
        if bool(funding.get("livemode")):
            raise RuntimeError("Stripe sandbox funding unexpectedly ran in live mode")
        if str(funding.get("status") or "") != "succeeded":
            raise RuntimeError(
                "Stripe sandbox funding PaymentIntent did not succeed: "
                f"status={funding.get('status') or 'unknown'}"
            )
        # Only a succeeded PaymentIntent holds funds that cleanup must refund.
        payment_intent_id = funding_id
        if int(funding.get("amount_received") or 0) != FUNDING_MINOR:
            raise RuntimeError("Stripe sandbox funding amount did not match £100")

        # Production payouts transfer from the available balance (no
        # source_transaction), so the funding must be available, as there.
        funded = before
        for check in range(BALANCE_CHECKS):
            if check:
                await asyncio.sleep(BALANCE_WAIT_SECONDS)
            funded = await client.retrieve_balance()
            if _available_minor(funded, CURRENCY) >= before_available + TRANSFER_MINOR:
                break
        else:
            try:
                funding_detail = _funding_summary(
                    await client.retrieve_test_payment_intent_funding(payment_intent_id)
                )
            except Exception as exc:  # diagnostics must not hide the real failure
                funding_detail = f"balance_transaction=unreadable:{type(exc).__name__}"
            raise RuntimeError(
                "Stripe sandbox funding did not make enough GBP available: "
                f"platform_country={platform_country or 'unknown'} payment_method={funding_method} "
                f"before[{_balance_summary(before)}] after[{_balance_summary(funded)}] "
                f"{funding_detail}"
            )

        transfer = await client.create_transfer(
            account_id=account_id,
            amount_minor=TRANSFER_MINOR,
            currency=CURRENCY,
            transfer_group=transfer_group,
            idempotency_key=transfer_key,
        )
        transfer_id = str(transfer.get("id") or "").strip()
        if not transfer_id.startswith("tr_"):
            raise RuntimeError("Stripe transfer did not return a valid transfer ID")
        if int(transfer.get("amount") or 0) != TRANSFER_MINOR:
            raise RuntimeError("Stripe transfer amount did not match £90")
        if bool(transfer.get("livemode")):
            raise RuntimeError("Stripe transfer unexpectedly ran in live mode")

        replay = await client.create_transfer(
            account_id=account_id,
            amount_minor=TRANSFER_MINOR,
            currency=CURRENCY,
            transfer_group=transfer_group,
            idempotency_key=transfer_key,
        )
        if str(replay.get("id") or "") != transfer_id:
            raise RuntimeError("Stripe transfer idempotency replay created a different transfer")

        reversal = await client.reverse_transfer(
            transfer_id=transfer_id,
            amount_minor=TRANSFER_MINOR,
            idempotency_key=reversal_key,
        )
        reversal_id = str(reversal.get("id") or "").strip()
        if not reversal_id.startswith("trr_"):
            raise RuntimeError("Stripe transfer reversal did not return a valid reversal ID")
        if int(reversal.get("amount") or 0) != TRANSFER_MINOR:
            raise RuntimeError("Stripe transfer reversal amount did not match £90")
        reversal_done = True

        reversal_replay = await client.reverse_transfer(
            transfer_id=transfer_id,
            amount_minor=TRANSFER_MINOR,
            idempotency_key=reversal_key,
        )
        if str(reversal_replay.get("id") or "") != reversal_id:
            raise RuntimeError(
                "Stripe transfer reversal idempotency replay returned a different reversal"
            )

        refund = await client.refund_test_payment_intent(
            payment_intent_id=payment_intent_id,
            idempotency_key=refund_key,
        )
        if str(refund.get("payment_intent") or "") != payment_intent_id:
            raise RuntimeError(
                "Stripe sandbox funding refund did not match the funding PaymentIntent"
            )
        if int(refund.get("amount") or 0) != FUNDING_MINOR:
            raise RuntimeError("Stripe sandbox funding refund amount did not match £100")
        refund_done = True

        print(
            json.dumps(
                {
                    "stripe_transfer_sandbox_selftest": "PASS",
                    "currency": CURRENCY.upper(),
                    "funding_minor": FUNDING_MINOR,
                    "transfer_minor": TRANSFER_MINOR,
                    "transfer_idempotent": True,
                    "reversal_minor": TRANSFER_MINOR,
                    "reversal_idempotent": True,
                    "funding_refunded": True,
                    "livemode": False,
                },
                sort_keys=True,
            )
        )
    finally:
        cleanup_errors: list[str] = []
        if transfer_id and not reversal_done:
            try:
                await client.reverse_transfer(
                    transfer_id=transfer_id,
                    amount_minor=TRANSFER_MINOR,
                    idempotency_key=f"{reversal_key}:cleanup",
                )
                reversal_done = True
            except Exception as exc:  # cleanup must preserve funding if reversal cannot be proven
                cleanup_errors.append(f"transfer_reversal:{type(exc).__name__}")

        if payment_intent_id and not refund_done and (transfer_id is None or reversal_done):
            try:
                await client.refund_test_payment_intent(
                    payment_intent_id=payment_intent_id,
                    idempotency_key=f"{refund_key}:cleanup",
                )
                refund_done = True
            except Exception as exc:
                cleanup_errors.append(f"funding_refund:{type(exc).__name__}")

        if cleanup_errors:
            raise RuntimeError(
                "Stripe sandbox transfer cleanup was incomplete: "
                + ",".join(cleanup_errors)
            )


def main() -> None:
    try:
        asyncio.run(_run())
    except StripeApiError as exc:
        raise SystemExit(
            f"Stripe transfer sandbox self-test failed: "
            f"status={exc.status_code} code={exc.code} detail={exc.detail}"
        ) from exc


if __name__ == "__main__":
    main()
