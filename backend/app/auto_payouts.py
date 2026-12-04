"""Pay sellers automatically once their money is released (plan 16 automation).

Owner decision 29 Nov 2026: "The payout should be automatic 7 days after a
delivery is marked delivered." The 7-day release (``funds_release``) makes the
money AVAILABLE; this job, run right after it, turns each seller's available
balance into a payout, approves it through the same checks as the founder's
Approve button (``stripe_connect.approve_payout_request``) and sends it
(``payout_execution.execute_payout``).

This deliberately overrides CLAUDE.md's "never automatically move real money"
for seller payouts, by the owner's decision. Guard rails:

* ``TCG_AUTO_PAYOUTS_ENABLED=false`` stops it; sending itself still needs
  ``TCG_STRIPE_PAYOUT_EXECUTION_ENABLED`` and, for live money,
  ``TCG_STRIPE_CONNECT_LIVE_ENABLED``.
* Payouts above ``TCG_AUTO_PAYOUT_MAX_MINOR`` (default £250) are created but
  wait for one founder tap.
* No payout while the seller has an open problem alert (price mismatch,
  delivery problem, negative balance, an eBay refund on one of their sales
  not yet put against the right card), a payout already in progress, a Stripe
  account that is not ready, or any sale whose fees/postage are unconfirmed
  (the shared approval refuses those; nothing is written).
* Founder (platform) owners are never paid out by this job.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

from fastapi import HTTPException

from .access_control import require_platform_admin
from .action_required import resolve_action_required, upsert_action_required
from .db import user_connection
from .finance import lock_owner_payout_balance
from .payout_execution import SENT_STATES, execute_payout
from .stripe_connect import approve_payout_request

log = logging.getLogger(__name__)

PROBLEM_CODES = ("SHOPIFY_ORDER_PRICE_MISMATCH", "DELIVERY_PROBLEM", "SELLER_BALANCE_NEGATIVE",
                 # An eBay refund not yet put against the right card (ebay_refunds.py).
                 "EBAY_REFUND_NOT_RECORDED", "EBAY_REFUND_NEEDS_REVIEW",
                 # Whatnot cancelled an order Drop Rate recorded as a sale (whatnot_sales.py).
                 "WHATNOT_ORDER_CANCELLED_AFTER_SALE")
DEFAULT_MAX_MINOR = 25_000
MAX_SEND_ATTEMPTS = 3
AUTO_KEY_PREFIX = "auto-after-delivery:"


def auto_payouts_enabled() -> bool:
    return os.getenv("TCG_AUTO_PAYOUTS_ENABLED", "true").strip().lower() != "false"


def auto_payout_max_minor() -> int:
    try:
        return max(0, int(os.getenv("TCG_AUTO_PAYOUT_MAX_MINOR", str(DEFAULT_MAX_MINOR))))
    except ValueError:
        return DEFAULT_MAX_MINOR


CANDIDATES_SQL = """
with balances as (
  select le.owner_id, coalesce(sum(le.amount_minor) filter (where le.funds_status='AVAILABLE'),0)::bigint as available
  from tcg.financial_ledger_entries le group by le.owner_id
)
select o.id as owner_id, b.available
from tcg.owners o
join balances b on b.owner_id=o.id
where o.active and o.owner_type='CONSIGNOR' and b.available > 0
  and not exists (select 1 from tcg.payout_requests p
                  where p.owner_id=o.id and p.status in ('REQUESTED','APPROVED'))
order by o.id
limit $1
"""

OPEN_PROBLEMS_SQL = """
select a.code from tcg.action_required_items a
where a.status='OPEN' and a.code = any($2::text[])
  and (a.metadata->>'owner_id' = $1::uuid::text
       or a.metadata->>'order_item_id' in (select oi.id::text from tcg.order_items oi where oi.owner_id=$1::uuid)
       -- order-wide alerts (eBay refunds, Whatnot cancellations): every owner with a card on the order
       or ((a.code in ('EBAY_REFUND_NOT_RECORDED','EBAY_REFUND_NEEDS_REVIEW')
            or a.code = 'WHATNOT_ORDER_CANCELLED_AFTER_SALE')
           and a.metadata->>'order_id' in (select oi.order_id::text from tcg.order_items oi
                                           where oi.owner_id=$1::uuid)))
limit 1
"""

UNSENT_SQL = f"""
select e.payout_request_id from tcg.stripe_payout_executions e
join tcg.payout_requests p on p.id=e.payout_request_id
where p.status='APPROVED' and p.request_origin='SCHEDULED' and p.schedule_cycle_key like '{AUTO_KEY_PREFIX}%'
  and e.state in ('PREPARED','FAILED') and e.attempt_count < $1
order by p.approved_at
limit $2
"""


async def _founder_owner_id(connection: Any) -> UUID:
    owner_id = await connection.fetchval(
        """select owner_id from tcg.owner_memberships
           where user_id=tcg.current_user_id() and active and role='PLATFORM_ADMIN'
             and tcg.is_platform_admin()
           order by created_at limit 1""")
    if owner_id is None:
        raise HTTPException(403, "Automatic payouts need a platform-admin actor")
    return owner_id


async def _tell_founder(connection: Any, founder_owner_id: UUID, seller_id: UUID, code: str, title: str,
                        detail: str, metadata: dict[str, Any]) -> None:
    await upsert_action_required(
        connection, owner_id=founder_owner_id, category="SETTLEMENT", code=code, entity_type="OWNER",
        entity_id=seller_id, dedupe_key=f"{code.lower()}:{seller_id}", title=title, detail=detail,
        recommended_action="Open Payouts in Founder HQ.", severity="MEDIUM",
        metadata={"owner_id": str(seller_id), **metadata})


async def run_auto_payouts(pool: Any, actor_user_id: UUID, request_id: str | None = None, *,
                           limit: int = 50) -> dict[str, int]:
    """Create, approve and send payouts for sellers with released money. Idempotent."""

    counts = {"candidates": 0, "sent": 0, "approved_waiting_to_send": 0, "waiting_founder": 0,
              "held_problem": 0, "held_not_ready": 0}
    if not auto_payouts_enabled():
        return counts
    request_id = request_id or f"auto-payout:{uuid4()}"
    cap = auto_payout_max_minor()
    async with user_connection(pool, actor_user_id, request_id) as connection:
        await require_platform_admin(connection)
        founder_owner_id = await _founder_owner_id(connection)
        candidates = await connection.fetch(CANDIDATES_SQL, limit)
    counts["candidates"] = len(candidates)
    for candidate in candidates:
        seller_id = candidate["owner_id"]
        approved_id: UUID | None = None
        try:
            async with user_connection(pool, actor_user_id, request_id) as connection:
                await require_platform_admin(connection)
                problem = await connection.fetchval(OPEN_PROBLEMS_SQL, seller_id, list(PROBLEM_CODES))
                if problem:
                    counts["held_problem"] += 1
                    continue
                async with connection.transaction():
                    await lock_owner_payout_balance(connection, seller_id)
                    available = int(await connection.fetchval(
                        """select coalesce(sum(amount_minor),0)::bigint from tcg.financial_ledger_entries
                           where owner_id=$1 and funds_status='AVAILABLE'""", seller_id) or 0)
                    reserved = int(await connection.fetchval(
                        """select coalesce(sum(amount_minor),0)::bigint from tcg.payout_requests
                           where owner_id=$1 and status in ('REQUESTED','APPROVED')""", seller_id) or 0)
                    amount = available - reserved
                    if amount <= 0:
                        continue
                    now = datetime.now(timezone.utc)
                    payout_id = uuid4()
                    payout = await connection.fetchrow(
                        """insert into tcg.payout_requests(id,owner_id,payout_code,amount_minor,currency,status,notes,
                             request_origin,schedule_cycle_key,scheduled_for)
                           values($1,$2,$3,$4,'GBP','REQUESTED',$5,'SCHEDULED',$6,$7)
                           returning id,version""",
                        payout_id, seller_id, f"PAY-AUTO-{now:%Y%m%d}-{payout_id.hex[:8].upper()}", amount,
                        "Automatic payout 7 days after delivery.", f"{AUTO_KEY_PREFIX}{payout_id}", now)
                    if amount > cap:
                        await _tell_founder(
                            connection, founder_owner_id, seller_id, "PAYOUT_WAITING_APPROVAL",
                            f"Payout of £{amount / 100:.2f} is waiting for your approval",
                            f"Automatic payouts above £{cap / 100:.2f} need one tap from you.",
                            {"payout_request_id": str(payout_id), "amount_minor": amount})
                        counts["waiting_founder"] += 1
                        continue
                    result = await approve_payout_request(
                        connection, payout_id=payout["id"], version=payout["version"],
                        approver_user_id=actor_user_id, approver_owner_id=founder_owner_id,
                        request_id=request_id)
                    approved_id = payout["id"] if not result["idempotent"] else None
                    await resolve_action_required(
                        connection, owner_id=founder_owner_id, dedupe_key=f"payout_not_ready:{seller_id}",
                        actor_user_id=actor_user_id)
        except HTTPException as exc:
            # The shared approval refused (Stripe not ready, unconfirmed fees, ...): its
            # transaction rolled back, so no request was created. Tell the founder once.
            counts["held_not_ready"] += 1
            reasons = exc.detail.get("blockers") if isinstance(exc.detail, dict) else None
            async with user_connection(pool, actor_user_id, request_id) as connection:
                await require_platform_admin(connection)
                await _tell_founder(
                    connection, founder_owner_id, seller_id, "PAYOUT_NOT_READY",
                    "A seller has money ready but can't be paid yet",
                    "Reasons: " + ", ".join(reasons or [str(exc.detail)]),
                    {"blockers": reasons or [], "available_minor": int(candidate["available"])})
            continue
        if approved_id is None:
            continue
        await _send(pool, actor_user_id, request_id, approved_id, counts)
    # Approved automatic payouts that were not sent yet (sending was switched off,
    # or Stripe failed): try again, at most MAX_SEND_ATTEMPTS times.
    async with user_connection(pool, actor_user_id, request_id) as connection:
        await require_platform_admin(connection)
        unsent = await connection.fetch(UNSENT_SQL, MAX_SEND_ATTEMPTS, limit)
    for row in unsent:
        await _send(pool, actor_user_id, request_id, row["payout_request_id"], counts)
    return counts


async def _send(pool: Any, actor_user_id: UUID, request_id: str, payout_request_id: UUID,
                counts: dict[str, int]) -> None:
    try:
        sent = await execute_payout(pool, actor_user_id, request_id, payout_request_id)
    except HTTPException as exc:
        sent = {"state": "REFUSED", "error_code": str(exc.detail)[:120]}
    if sent.get("state") in SENT_STATES:
        counts["sent"] += 1
        return
    counts["approved_waiting_to_send"] += 1
    if sent.get("state") != "DISABLED":
        log.warning("AUTO_PAYOUT_NOT_SENT payout_request_id=%s state=%s code=%s",
                    payout_request_id, sent.get("state"), sent.get("error_code"))
