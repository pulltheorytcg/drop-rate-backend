"""Release a seller's money 7 days after the buyer received the card (plan 16 WP-C3).

Owner decision 9 (28 Nov 2026): funds become available 7 days after delivery.
Delivery comes from ``tcg.order_item_fulfilments.delivered_at`` (carrier via
Shopify, the founder, or assumed 5 days after posting).

Ledger rows are immutable (``financial_ledger_immutable``), so a release is two
new rows per sold card, written in one transaction:

* ``ADJUSTMENT  -X  PENDING``    source_key ``release:<order_item_id>:pending``
* ``ADJUSTMENT  +X  AVAILABLE``  source_key ``release:<order_item_id>:available``

An open ``EBAY_REFUND_NOT_RECORDED`` or ``EBAY_REFUND_NEEDS_REVIEW`` founder
alert on the order holds the release (``ebay_refunds.py``): eBay shows a
refund Drop Rate has not been able to put against the right card yet. An open
``WHATNOT_ORDER_CANCELLED_AFTER_SALE`` alert holds it the same way.

X is everything still PENDING for that order item (sale, minus commission,
minus refunds and their commission reversals), so a partly refunded card
releases only what is left and a fully refunded card releases nothing. The
unique source keys make the release happen once even if two runs overlap, and
the per-item advisory lock is the same one the commission trigger takes for
refunds, so a refund and a release never interleave.

Nothing here moves real money: it only changes what the seller can withdraw.
"""
from __future__ import annotations

import logging
from typing import Any
from uuid import UUID, uuid4

from .access_control import require_platform_admin
from .channel_alerts import ORDER_HOLD_CODES
from .db import user_connection

log = logging.getLogger(__name__)

RELEASE_AFTER_DAYS = 7

DUE_SQL = """
select oi.id as order_item_id, oi.owner_id, oi.order_id, f.delivered_at
from tcg.order_item_fulfilments f
join tcg.order_items oi on oi.id=f.order_item_id
join tcg.orders o on o.id=oi.order_id
where f.delivered_at is not null
  and f.delivered_at <= now() - make_interval(days => $1)
  and o.status in ('PAID','PARTIALLY_REFUNDED')
  -- Fees and postage must be confirmed first (sale_reconciliation), so a fee
  -- that settles late is never left pending after the money was released.
  and exists (
    select 1 from tcg.order_item_reconciliations rec
    where rec.order_item_id=oi.id
      and rec.fees_reconciled_at is not null and rec.shipping_cost_reconciled_at is not null)
  and not exists (
    select 1 from tcg.financial_ledger_entries le
    where le.source_key = 'release:' || oi.id::text || ':available')
  -- eBay shows a refund on the order that is not (fully) recorded yet
  -- (ebay_refunds.py): hold until the founder alert is closed.
  and not exists (
    select 1 from tcg.action_required_items a
    where a.status='OPEN' and a.code = any($3::text[])
      and a.metadata->>'order_id' = oi.order_id::text)
order by f.delivered_at, oi.id
limit $2
"""


HELD_SQL = """
select exists(select 1 from tcg.action_required_items a
              where a.status='OPEN' and a.code = any($1::text[]) and a.metadata->>'order_id' = $2)
"""


def release_keys(order_item_id: UUID) -> tuple[str, str]:
    return f"release:{order_item_id}:pending", f"release:{order_item_id}:available"


async def release_one(connection: Any, order_item_id: UUID, owner_id: UUID, order_id: UUID) -> int:
    """Release one order item inside the caller's transaction. Returns the amount released (0 if none)."""

    await connection.execute("select pg_advisory_xact_lock(hashtext($1))", str(order_item_id))
    pending_key, available_key = release_keys(order_item_id)
    if await connection.fetchval(
            "select exists(select 1 from tcg.financial_ledger_entries where source_key=$1)", available_key):
        return 0
    # Checked again under the lock: an eBay refund hold raised after the due
    # list was read still stops this release.
    if await connection.fetchval(HELD_SQL, list(ORDER_HOLD_CODES), str(order_id)):
        log.info("FUNDS_RELEASE_HELD order_item_id=%s reason=open_order_hold", order_item_id)
        return 0
    pending = int(await connection.fetchval(
        """select coalesce(sum(amount_minor),0)::bigint from tcg.financial_ledger_entries
           where order_item_id=$1 and owner_id=$2 and funds_status='PENDING'""",
        order_item_id, owner_id) or 0)
    if pending <= 0:
        if pending < 0:
            log.warning("FUNDS_RELEASE_NEGATIVE_PENDING order_item_id=%s amount=%s", order_item_id, pending)
        return 0
    note = f"Released {RELEASE_AFTER_DAYS} days after the buyer received the card."
    await connection.execute(
        """insert into tcg.financial_ledger_entries(owner_id,order_id,order_item_id,entry_type,amount_minor,
             currency,funds_status,source_key,notes)
           values($1,$2,$3,'ADJUSTMENT',$4,'GBP','PENDING',$5,$6)""",
        owner_id, order_id, order_item_id, -pending, pending_key, note)
    await connection.execute(
        """insert into tcg.financial_ledger_entries(owner_id,order_id,order_item_id,entry_type,amount_minor,
             currency,funds_status,source_key,available_at,notes)
           values($1,$2,$3,'ADJUSTMENT',$4,'GBP','AVAILABLE',$5,now(),$6)""",
        owner_id, order_id, order_item_id, pending, available_key, note)
    return pending


async def release_due_funds(pool: Any, actor_user_id: UUID, request_id: str | None = None, *,
                            limit: int = 100) -> dict[str, int]:
    """Release every order item whose delivery was at least 7 days ago. Runs as a platform admin."""

    request_id = request_id or f"funds-release:{uuid4()}"
    async with user_connection(pool, actor_user_id, request_id) as connection:
        await require_platform_admin(connection)
        due = await connection.fetch(DUE_SQL, RELEASE_AFTER_DAYS, limit, list(ORDER_HOLD_CODES))
    counts = {"due": len(due), "released": 0, "released_minor": 0, "nothing_pending": 0, "failed": 0}
    for row in due:
        try:
            async with user_connection(pool, actor_user_id, request_id) as connection:
                await require_platform_admin(connection)
                amount = await release_one(connection, row["order_item_id"], row["owner_id"], row["order_id"])
        except Exception as exc:  # noqa: BLE001 - one bad row must not stop the others
            counts["failed"] += 1
            log.error("FUNDS_RELEASE_FAILED order_item_id=%s type=%s", row["order_item_id"], type(exc).__name__)
            continue
        if amount > 0:
            counts["released"] += 1
            counts["released_minor"] += amount
        else:
            counts["nothing_pending"] += 1
    return counts


RELEASE_LOOP_SECONDS = 3600
RELEASE_LOOP_FIRST_DELAY_SECONDS = 600


async def run_funds_release_loop(pool: Any, actor_user_id: str) -> None:
    """Hourly: record eBay fees, confirm fees/postage, release funds 7 days after delivery, then pay sellers.

    Each stage runs on its own so a failure in one (logged) never stops the
    others; everything is retried on the next run.
    """

    import asyncio

    from .auto_payouts import run_auto_payouts
    from .ebay_fees import run_ebay_fee_pass
    from .sale_alerts import run_sale_alerts
    from .sale_reconciliation import reconcile_sales
    from .whatnot_fees import run_whatnot_fee_pass

    await asyncio.sleep(RELEASE_LOOP_FIRST_DELAY_SECONDS)
    actor = UUID(str(actor_user_id))
    while True:
        # EBAY_FEES is a no-op unless TCG_EBAY_FEE_RECORDING_ENABLED is on.
        # WHATNOT_FEES is a no-op (no query, no call) unless TCG_WHATNOT_FEE_RECORDING_ENABLED is on.
        for stage, job in (("EBAY_FEES", run_ebay_fee_pass), ("WHATNOT_FEES", run_whatnot_fee_pass),
                           ("SALE_RECONCILE", reconcile_sales),
                           ("FUNDS_RELEASE", release_due_funds), ("AUTO_PAYOUT", run_auto_payouts),
                           # Read only: founder alerts about sold cards; never changes money.
                           ("SALE_ALERTS", run_sale_alerts)):
            try:
                counts = await job(pool, actor)
                if any(counts.values()):
                    log.info("%s %s", stage, " ".join(f"{k}={v}" for k, v in counts.items()))
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - background loop must keep running
                log.error("%s_LOOP_FAILED type=%s", stage, type(exc).__name__)
        await asyncio.sleep(RELEASE_LOOP_SECONDS)
