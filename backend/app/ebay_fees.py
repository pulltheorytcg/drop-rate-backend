"""Record eBay's selling fee for every eBay sale (owner requirement, 2 Dec 2026).

Where the figure comes from
---------------------------
eBay's Sell Fulfillment ``getOrder`` response carries ``totalMarketplaceFee``:
"the cumulative fees accrued for the order and deducted from the seller
payout" (Fulfillment API v1.20.7 contract). It is returned under the
``sell.fulfillment`` scope the seller connection already holds, so no new
eBay consent is needed. It is one total per order: the split into final value
fee, fixed per-order fee and regulatory operating fee, and any promoted-listing
charge billed separately, are only in the Sell Finances API, which needs the
``sell.finances`` scope (a re-consent) and signed requests for UK sellers.

What is written
---------------
One ``PLATFORM_FEE`` ledger row per sold line, negative, ``PENDING``, against
the same owner, order and order item as the sale. ``PLATFORM_FEE`` is the type
the founder's manual eBay fee route already uses and every balance, release,
payout and finance screen already reads, so no migration is needed. The order
total is split across lines by sale price with ``finance.allocate_minor`` (the
same split as the manual route), so no penny is lost or created.

Exactly once
------------
* source key ``ebay-fee:<eBay order id>:<eBay line item id>`` is unique;
* the per-order advisory lock is the one the manual route takes;
* a line whose fees are already confirmed (by this module or by a founder) or
  that already has a ``PLATFORM_FEE`` row is never written again;
* ``order_item_reconciliations.fees_reconciled_at`` is set in the same
  transaction, which is also what the 7-day release waits for, so money is
  never released before the fee is taken off.

When eBay has no fee yet (missing or 0.00, payment still pending) nothing is
written and the sale stays "fees not confirmed"; the hourly pass asks again.
Refunded, cancelled, non-GBP or otherwise unusual orders are left for a person.

What the recorded fee includes, and what it does not
----------------------------------------------------
Included: whatever eBay puts in ``totalMarketplaceFee`` for the order (the
final value fee on item + postage, the fixed per-order fee and the
regulatory operating fee). Not included: promoted-listing (advertising)
charges and monthly listing/insertion fees, which eBay bills separately and
are only visible in the Sell Finances API; international or currency fees
(non-GBP orders are left for a person). Drop Rate pays those separately; the
card's owner is not charged for them.

Keeping the hourly pass moving (``tcg.ebay_fee_checks``)
-------------------------------------------------------
Every check of an order is remembered: status, reason, number of tries and
when to try again (1h, 2h, 4h ... at most 24h). An order that needs a person,
never gets a fee, or cannot be read stops being tried after a bounded number
of tries and the founder gets an Action Required item (``EBAY_FEE_NOT_RECORDED``).
Never-checked orders (new sales) are taken first, then the least recently
checked, so stuck orders can never stop a new sale getting its fee. Before the
table exists (migration not yet applied) the pass takes the newest orders
first instead, which also always reaches a new sale.

Re-reading a recorded fee
-------------------------
While the table exists, a fee this module recorded is read again from eBay
once a day for ``RECHECK_FOR_DAYS`` days. If eBay's figure changed and no line
of the order has been released, an adjusting ``PLATFORM_FEE`` row is added
(source key ``ebay-fee-adjust:<order>:<line>:<n>``; the original row is never
edited). If any line was already released nothing is written and the founder
is alerted (``EBAY_FEE_CHANGED_AFTER_RELEASE``).

Refunds
-------
``reverse_fee_after_refund`` gives the recorded fee back to the card's owner
once (source key ``ebay-fee-reversal:<order item>``) when the line is fully
refunded or the order cancelled: by the fee eBay kept if eBay's order shows
it, otherwise in full with a founder alert. A part refund is not guessed at:
the founder is alerted with the amounts. It is called by ``refunds.py`` when a
refund is recorded and by ``ebay_refunds.py``, which records the refund
itself for every card on the order (whoever owns it) when eBay shows one: from
the order notification, this hourly pass and the daily re-read.

Nothing here moves real money or changes anything on eBay: one read of the
order, then ledger rows.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Query, Request
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field

from .access_control import require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .ebay_sell_client import EbaySellApiError
from .ebay_seller_connection import seller_client
from .finance import allocate_minor
from .settings import get_settings

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/finance/ebay/fees", tags=["ebay-fees"])

FEES_SOURCE = "EBAY_ORDER_TOTAL_MARKETPLACE_FEE"
FEE_NOTE = "eBay selling fee for this sale, from eBay's order record (totalMarketplaceFee)."
ADJUST_NOTE = "eBay changed its fee for this order after it was first recorded; difference only."
REVERSAL_NOTE = "eBay fee given back: the sale was fully refunded or cancelled."
LOOKBACK_DAYS = 120
APPLY_CONFIRMATION = "RECORD_EBAY_FEES"

# Hourly pass back-off (finding B). Tries before the founder is alerted and the
# order is no longer tried automatically, by the last outcome.
MAX_TRIES = {"WAITING": 20, "REVIEW": 4, "FETCH_FAILED": 12}
BACKOFF_MAX_HOURS = 24
# Re-reading a recorded fee (finding D): once a day for 30 days.
RECHECK_HOURS = 24
RECHECK_FOR_DAYS = 30
RECHECK_LIMIT = 25

# eBay payment states in which the fee total is final enough to record. A part
# refund does not stop the fee being recorded (eBay's figure as it stands);
# ebay_refunds.py then records the refund and the fee follows the refund rules.
_PAID = "PAID"
_FEE_RECORDABLE = {_PAID, "PARTIALLY_REFUNDED"}
_WAITING_PAYMENT = {"", "PENDING"}


@dataclass(frozen=True)
class EbayOrderFee:
    """What eBay's order record says about the fee.

    ``status`` is KNOWN (record ``amount_minor``), WAITING (ask again later)
    or REVIEW (a person must look; nothing is recorded automatically).
    """

    status: str
    amount_minor: int | None
    reason: str


def fee_source_key(ebay_order_id: str, ebay_line_item_id: str) -> str:
    return f"ebay-fee:{ebay_order_id}:{ebay_line_item_id}"


def fee_adjust_key(ebay_order_id: str, ebay_line_item_id: str, number: int) -> str:
    return f"ebay-fee-adjust:{ebay_order_id}:{ebay_line_item_id}:{number}"


def fee_reversal_key(order_item_id: UUID | str) -> str:
    return f"ebay-fee-reversal:{order_item_id}"


def backoff_hours(attempts: int) -> int:
    """1, 2, 4, 8, 16, then 24 hours between tries."""

    return min(2 ** max(attempts - 1, 0), BACKOFF_MAX_HOURS)


def ebay_refund_state(order: Any) -> str:
    """NONE, PARTIAL or FULL, from eBay's payment and cancellation status."""

    if not isinstance(order, dict):
        return "NONE"
    cancel = order.get("cancelStatus")
    cancel_state = str(cancel.get("cancelState") or "") if isinstance(cancel, dict) else ""
    payment = str(order.get("orderPaymentStatus") or "").upper()
    if cancel_state == "CANCELED" or payment == "FULLY_REFUNDED":
        return "FULL"
    if payment == "PARTIALLY_REFUNDED":
        return "PARTIAL"
    return "NONE"


def fee_value_minor(order: Any) -> int | None:
    """eBay's current ``totalMarketplaceFee`` in pence, whatever the order state; None if absent or unusable."""

    return _gbp_pence(order.get("totalMarketplaceFee") if isinstance(order, dict) else None)


def _gbp_pence(money: Any) -> int | None:
    if not isinstance(money, dict) or str(money.get("currency") or "").upper() != "GBP":
        return None
    try:
        amount = Decimal(str(money.get("value")))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not amount.is_finite() or amount < 0:
        return None
    return int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def line_paid_amount(line: Any) -> Any:
    """eBay's amount object for what the buyer paid for one order line.

    ``lineItemCost`` is the price before discounts. When a multi-buy, coupon or
    other seller discount applies, eBay adds ``discountedLineItemCost``, the
    price after it (Fulfillment API, getOrder); it is absent otherwise.
    """

    if not isinstance(line, dict):
        return None
    discounted = line.get("discountedLineItemCost")
    if isinstance(discounted, dict) and discounted.get("value") not in (None, ""):
        return discounted
    return line.get("lineItemCost")


def recorded_fee_share(total_minor: int, ebay_order: Any, recorded_line_ids: set[str]) -> int | None:
    """The part of eBay's order fee that belongs to the lines Drop Rate recorded.

    eBay gives one fee for the whole order. An order can also hold items listed
    on eBay by hand, which Drop Rate does not record; their part of the fee must
    not be charged to the owners of the recorded cards. The total is split over
    every eBay line by the price paid, as it is between recorded cards. None means the
    share cannot be worked out: the caller records nothing.
    """

    lines = ebay_order.get("lineItems") if isinstance(ebay_order, dict) else None
    if not isinstance(lines, list) or not lines or not recorded_line_ids:
        return None
    ids = [str(line.get("lineItemId") or "").strip() if isinstance(line, dict) else "" for line in lines]
    if "" in ids or len(set(ids)) != len(ids) or not recorded_line_ids <= set(ids):
        return None
    if recorded_line_ids == set(ids):
        return total_minor
    costs = [_gbp_pence(line_paid_amount(line)) for line in lines]
    if any(cost is None for cost in costs) or not any(costs):
        return None
    shares = allocate_minor(total_minor, [int(cost or 0) for cost in costs])
    return sum(share for line_id, share in zip(ids, shares) if line_id in recorded_line_ids)


def read_order_fee(order: Any) -> EbayOrderFee:
    """Read ``totalMarketplaceFee`` from a getOrder response, failing closed."""

    if not isinstance(order, dict):
        return EbayOrderFee("REVIEW", None, "eBay order response is not an object")
    cancel = order.get("cancelStatus")
    cancel_state = str(cancel.get("cancelState") or "") if isinstance(cancel, dict) else ""
    if cancel_state not in {"", "NONE_REQUESTED"}:
        return EbayOrderFee("REVIEW", None, "eBay shows a cancellation on this order")
    payment = str(order.get("orderPaymentStatus") or "").upper()
    if payment in _WAITING_PAYMENT:
        return EbayOrderFee("WAITING", None, "eBay has not confirmed the buyer's payment yet")
    if payment not in _FEE_RECORDABLE:
        return EbayOrderFee("REVIEW", None, "eBay shows a full refund or failed payment on this order")
    fee = order.get("totalMarketplaceFee")
    if not isinstance(fee, dict) or fee.get("value") in (None, ""):
        return EbayOrderFee("WAITING", None, "eBay has not given a fee for this order yet")
    if str(fee.get("currency") or "").upper() != "GBP":
        return EbayOrderFee("REVIEW", None, "eBay's fee is not in pounds")
    try:
        amount = Decimal(str(fee.get("value")))
    except (InvalidOperation, TypeError, ValueError):
        return EbayOrderFee("REVIEW", None, "eBay's fee is not a valid amount")
    if not amount.is_finite() or amount < 0:
        return EbayOrderFee("REVIEW", None, "eBay's fee is not a valid amount")
    minor = int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    if minor == 0:
        # A real eBay sale always carries a fee; 0.00 means "not worked out yet".
        # A genuine nil fee can be confirmed with the founder's manual route.
        return EbayOrderFee("WAITING", None, "eBay shows a fee of 0.00 so far")
    return EbayOrderFee("KNOWN", minor, "eBay's fee for the order")


async def apply_order_fee(
    connection: Any,
    *,
    order_id: UUID,
    ebay_order_id: str,
    fee_minor: int,
    ebay_order: Any,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Split one order's eBay fee across its sold lines inside the caller's transaction.

    ``fee_minor`` is eBay's fee for the whole order; only the recorded lines'
    share of it is used (``recorded_fee_share``).

    Returns a dict with ``status``: RECORDED, WOULD_RECORD (dry run),
    ALREADY_RECORDED, REVIEW or NOT_FOUND. Only RECORDED writes anything.
    """

    if fee_minor <= 0:
        raise ValueError("fee_minor must be positive")
    await connection.execute("select pg_advisory_xact_lock(hashtext($1))", str(order_id))
    rows = await connection.fetch(
        """
        select o.source, o.status as order_status, o.source_reference,
               oi.id as order_item_id, oi.owner_id, oi.net_sale_minor,
               l.ebay_order_id, l.ebay_line_item_id,
               rec.fees_reconciled_at, rec.fees_source,
               (select coalesce(-sum(le.amount_minor),0)::bigint
                  from tcg.financial_ledger_entries le
                 where le.order_item_id=oi.id and le.entry_type='PLATFORM_FEE') as recorded_fee_minor,
               (select coalesce(sum(le.amount_minor),0)::bigint
                  from tcg.financial_ledger_entries le
                 where le.order_item_id=oi.id
                   and le.entry_type in ('SALE_REVENUE','SHIPPING_REVENUE')) as gross_minor
        from tcg.orders o
        join tcg.order_items oi on oi.order_id=o.id
        left join tcg.ebay_order_item_links l on l.order_item_id=oi.id
        left join tcg.order_item_reconciliations rec on rec.order_item_id=oi.id
        where o.id=$1
        order by oi.id
        -- The app may not update order_items (finance foundation migration), and a
        -- row lock needs that right; lock the order row instead. Every fee writer
        -- also holds the per-order advisory lock taken above.
        for update of o
        """,
        order_id,
    )
    base: dict[str, Any] = {"order_id": str(order_id), "ebay_order_id": ebay_order_id,
                            "ebay_fee_minor": fee_minor, "lines": []}
    if not rows:
        return {**base, "status": "NOT_FOUND", "reason": "Order not found"}

    def review(reason: str) -> dict[str, Any]:
        return {**base, "status": "REVIEW", "reason": reason}

    if rows[0]["source"] != "EBAY":
        return review("This is not an eBay order")
    if str(rows[0]["source_reference"] or "") != ebay_order_id:
        return review("eBay order number does not match the recorded sale")
    if any(row["ebay_line_item_id"] is None or row["ebay_order_id"] != ebay_order_id for row in rows):
        return review("A sold line has no eBay line reference")
    share = recorded_fee_share(fee_minor, ebay_order, {str(row["ebay_line_item_id"]) for row in rows})
    if not share:
        return review("eBay's fee could not be split between the recorded cards and the rest of the order")
    fee_minor = base["ebay_fee_minor"] = share

    recorded_total = sum(int(row["recorded_fee_minor"]) for row in rows)
    confirmed = [row for row in rows if row["fees_reconciled_at"] is not None]
    if confirmed or recorded_total:
        if len(confirmed) != len(rows):
            return review("Fees are confirmed on some lines of this order but not all")
        return {
            **base, "status": "ALREADY_RECORDED", "recorded_fee_minor": recorded_total,
            "matches_ebay": recorded_total == fee_minor,
            "reason": ("Fee already recorded" if recorded_total == fee_minor
                       else "Fee already recorded with a different amount; nothing was changed"),
        }
    if rows[0]["order_status"] not in {"PAID", "PARTIALLY_REFUNDED"}:
        # A part refund (recorded before the fee was) does not stop the fee:
        # left unrecorded, the line could never be released.
        return review("The recorded order is fully refunded or cancelled")
    if fee_minor >= sum(int(row["gross_minor"]) for row in rows):
        return review("eBay's fee is not less than what the buyer paid")

    shares = allocate_minor(fee_minor, [int(row["net_sale_minor"]) for row in rows])
    lines = [
        {
            "order_item_id": str(row["order_item_id"]),
            "owner_id": str(row["owner_id"]),
            "ebay_line_item_id": row["ebay_line_item_id"],
            "fee_minor": shares[index],
            "source_key": fee_source_key(ebay_order_id, row["ebay_line_item_id"]),
        }
        for index, row in enumerate(rows)
    ]
    if dry_run:
        return {**base, "status": "WOULD_RECORD", "lines": lines, "reason": "Nothing was written (dry run)"}

    source = f"{FEES_SOURCE}:{fee_minor}"
    for index, row in enumerate(rows):
        if shares[index]:
            await connection.execute(
                """
                insert into tcg.financial_ledger_entries(
                  owner_id,order_id,order_item_id,entry_type,amount_minor,
                  currency,funds_status,source_key,occurred_at,notes
                ) values($1,$2,$3,'PLATFORM_FEE',$4,'GBP','PENDING',$5,clock_timestamp(),$6)
                on conflict(source_key) do nothing
                """,
                row["owner_id"], order_id, row["order_item_id"], -shares[index],
                lines[index]["source_key"], FEE_NOTE,
            )
        await connection.execute(
            """
            insert into tcg.order_item_reconciliations(
              order_item_id,order_id,owner_id,fees_reconciled_at,fees_source
            ) values($1,$2,$3,clock_timestamp(),$4)
            on conflict(order_item_id) do update
              set fees_reconciled_at=clock_timestamp(), fees_source=$4,
                  updated_at=clock_timestamp(),
                  version=tcg.order_item_reconciliations.version+1
              where tcg.order_item_reconciliations.fees_reconciled_at is null
            """,
            row["order_item_id"], order_id, row["owner_id"], source,
        )
    return {**base, "status": "RECORDED", "lines": lines, "reason": "Fee recorded"}


async def reverse_fee_after_refund(
    connection: Any,
    *,
    order_item_id: UUID,
    kept_fee_minor: int | None = None,
    funds_status: str | None = None,
) -> dict[str, Any]:
    """Give the recorded eBay fee back to the card's owner after a full refund, once. Caller's transaction.

    ``kept_fee_minor`` is the part of this line's fee eBay kept, when eBay's
    order shows it; None means unknown, and the fee is reversed in full (the
    caller alerts the founder). A part refund writes nothing and returns
    PARTIAL with the amounts. ``funds_status`` lets the caller put the
    reversal in the same bucket as the refund it belongs to; by default it is
    AVAILABLE once the line's money was released (WP-C5 rule) and PENDING before.

    Status: REVERSED, ALREADY_REVERSED, PARTIAL, NOT_REFUNDED, NO_FEE,
    KEPT_BY_EBAY or NOT_EBAY. Only REVERSED writes.
    """

    # Same per-item lock as the 7-day release and the commission trigger.
    await connection.execute("select pg_advisory_xact_lock(hashtext($1))", str(order_item_id))
    key = fee_reversal_key(order_item_id)
    row = await connection.fetchrow(
        """
        select o.source, o.status as order_status, o.source_reference, oi.order_id, oi.owner_id,
               oi.net_sale_minor, l.ebay_line_item_id,
               (select coalesce(sum(re.amount_minor),0)::bigint from tcg.refund_events re
                 where re.order_item_id=oi.id) as refunded_minor,
               (select coalesce(-sum(le.amount_minor),0)::bigint from tcg.financial_ledger_entries le
                 where le.order_item_id=oi.id and le.entry_type='PLATFORM_FEE') as fee_minor,
               exists(select 1 from tcg.financial_ledger_entries le where le.source_key=$2) as reversed,
               exists(select 1 from tcg.financial_ledger_entries le
                       where le.source_key='release:' || oi.id::text || ':available') as released
        from tcg.order_items oi
        join tcg.orders o on o.id=oi.order_id
        left join tcg.ebay_order_item_links l on l.order_item_id=oi.id
        where oi.id=$1
        """,
        order_item_id, key,
    )
    if row is None or row["source"] != "EBAY":
        return {"status": "NOT_EBAY", "order_item_id": str(order_item_id)}
    out: dict[str, Any] = {
        "order_item_id": str(order_item_id), "owner_id": str(row["owner_id"]),
        "ebay_order_id": row["source_reference"], "ebay_line_item_id": row["ebay_line_item_id"],
        "net_sale_minor": int(row["net_sale_minor"]), "refunded_minor": int(row["refunded_minor"]),
        "fee_minor": int(row["fee_minor"]), "released": bool(row["released"]),
    }
    if row["reversed"]:
        return {**out, "status": "ALREADY_REVERSED"}
    if int(row["fee_minor"]) <= 0:
        return {**out, "status": "NO_FEE"}
    full = row["order_status"] == "CANCELLED" or int(row["refunded_minor"]) >= int(row["net_sale_minor"])
    if not full:
        return {**out, "status": "PARTIAL" if int(row["refunded_minor"]) > 0 else "NOT_REFUNDED"}
    kept = 0 if kept_fee_minor is None else min(max(int(kept_fee_minor), 0), int(row["fee_minor"]))
    amount = int(row["fee_minor"]) - kept
    if amount <= 0:
        return {**out, "status": "KEPT_BY_EBAY", "kept_fee_minor": kept}
    bucket = funds_status or ("AVAILABLE" if row["released"] else "PENDING")
    inserted = await connection.fetchval(
        """
        insert into tcg.financial_ledger_entries(
          owner_id,order_id,order_item_id,entry_type,amount_minor,
          currency,funds_status,source_key,occurred_at,available_at,notes
        ) values($1,$2,$3,'PLATFORM_FEE',$4,'GBP',$5,$6,clock_timestamp(),
                 case when $5='AVAILABLE' then clock_timestamp() else null end,$7)
        on conflict(source_key) do nothing
        returning 1
        """,
        row["owner_id"], row["order_id"], order_item_id, amount, bucket, key, REVERSAL_NOTE,
    )
    if not inserted:
        return {**out, "status": "ALREADY_REVERSED"}
    return {**out, "status": "REVERSED", "reversed_minor": amount, "kept_fee_minor": kept,
            "funds_status": bucket, "in_full": kept_fee_minor is None}


async def alert_after_reversal(pool: Any, outcome: dict[str, Any]) -> None:
    """Founder alert for a reversal made without eBay's figure, or a part refund. Never raises."""

    from .channel_alerts import EBAY_FEE_PARTIAL_REFUND, EBAY_FEE_REVERSED_IN_FULL, raise_channel_alert

    status = outcome.get("status")
    if status == "REVERSED" and outcome.get("in_full"):
        code = EBAY_FEE_REVERSED_IN_FULL
    elif status == "PARTIAL":
        code = EBAY_FEE_PARTIAL_REFUND
    else:
        return
    reference = f"{outcome.get('ebay_order_id')} line {outcome.get('ebay_line_item_id')}"
    await raise_channel_alert(pool, code, reference, metadata={
        key: outcome.get(key) for key in ("order_item_id", "owner_id", "net_sale_minor", "refunded_minor",
                                          "fee_minor", "reversed_minor", "released")})


async def record_fee_for_order(
    pool: Any,
    actor_user_id: UUID,
    *,
    order_id: UUID,
    ebay_order: Any,
    request_id: str,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Record (or, in a dry run, plan) the fee for one recorded eBay order. Runs as a platform admin."""

    ebay_order_id = str(ebay_order.get("orderId") or "").strip() if isinstance(ebay_order, dict) else ""
    fee = read_order_fee(ebay_order)
    if fee.status != "KNOWN" or not ebay_order_id:
        return {"order_id": str(order_id), "ebay_order_id": ebay_order_id, "ebay_fee_minor": None, "lines": [],
                "status": fee.status if ebay_order_id else "REVIEW",
                "reason": fee.reason if ebay_order_id else "eBay order response has no order number"}
    async with user_connection(pool, actor_user_id, request_id) as connection:
        await require_platform_admin(connection)
        return await apply_order_fee(connection, order_id=order_id, ebay_order_id=ebay_order_id,
                                     fee_minor=int(fee.amount_minor or 0), ebay_order=ebay_order,
                                     dry_run=dry_run)


CHECKS_READY_SQL = "select to_regclass('tcg.ebay_fee_checks') is not null"

# With tcg.ebay_fee_checks: skip orders that are backing off or given up; take
# never-checked orders (new sales) first, then the least recently checked.
UNCONFIRMED_SQL = """
select o.id as order_id, o.source_reference, o.order_number, o.placed_at, count(*)::int as line_count
from tcg.orders o
join tcg.order_items oi on oi.order_id=o.id
left join tcg.order_item_reconciliations rec on rec.order_item_id=oi.id
left join tcg.ebay_fee_checks chk on chk.order_id=o.id
where o.source='EBAY'
  and rec.fees_reconciled_at is null
  and ($1::uuid[] is not null or (
        o.placed_at > now() - make_interval(days => $2)
        and chk.given_up_at is null
        and coalesce(chk.next_check_at, '-infinity'::timestamptz) <= now()))
  and ($1::uuid[] is null or o.id = any($1::uuid[]))
group by o.id, chk.order_id
order by chk.last_checked_at nulls first, o.placed_at, o.id
limit $3
"""

# Before the migration is applied: newest first, so a new sale is always reached.
UNCONFIRMED_NEWEST_FIRST_SQL = """
select o.id as order_id, o.source_reference, o.order_number, o.placed_at, count(*)::int as line_count
from tcg.orders o
join tcg.order_items oi on oi.order_id=o.id
left join tcg.order_item_reconciliations rec on rec.order_item_id=oi.id
where o.source='EBAY'
  and rec.fees_reconciled_at is null
  and ($1::uuid[] is not null or o.placed_at > now() - make_interval(days => $2))
  and ($1::uuid[] is null or o.id = any($1::uuid[]))
group by o.id
order by o.placed_at desc, o.id
limit $3
"""

_COUNT_KEYS = {"RECORDED": "recorded", "WOULD_RECORD": "would_record", "ALREADY_RECORDED": "already_recorded",
               "WAITING": "waiting", "REVIEW": "needs_review", "NOT_FOUND": "needs_review",
               "FETCH_FAILED": "fetch_failed"}


async def checks_table_ready(connection: Any) -> bool:
    return bool(await connection.fetchval(CHECKS_READY_SQL))


async def note_check(connection: Any, order_id: UUID, status: str, reason: str) -> dict[str, Any]:
    """Remember the outcome of one check and when to try again. Caller's transaction; needs the table.

    Returns ``attempts`` and ``gave_up`` (True only on the try that reaches the limit).
    """

    if status in {"RECORDED", "ALREADY_RECORDED"}:
        await connection.execute(
            """
            insert into tcg.ebay_fee_checks(order_id,last_status,reason,attempts,last_checked_at)
            values($1,'RECORDED',$2,0,now())
            on conflict(order_id) do update
              set last_status='RECORDED', reason=$2, attempts=0, last_checked_at=now(),
                  next_check_at=null, given_up_at=null, updated_at=now()
            """,
            order_id, reason[:500],
        )
        return {"attempts": 0, "gave_up": False}
    kind = status if status in MAX_TRIES else "REVIEW"
    prior = await connection.fetchrow(
        "select attempts, given_up_at from tcg.ebay_fee_checks where order_id=$1 for update", order_id)
    attempts = (int(prior["attempts"]) if prior else 0) + 1
    gave_up = attempts >= MAX_TRIES[kind]
    await connection.execute(
        """
        insert into tcg.ebay_fee_checks(order_id,last_status,reason,attempts,last_checked_at,next_check_at,
                                        given_up_at)
        values($1,$2,$3,$4,now(),now()+make_interval(hours => $5), case when $6 then now() end)
        on conflict(order_id) do update
          set last_status=$2, reason=$3, attempts=$4, last_checked_at=now(),
              next_check_at=now()+make_interval(hours => $5),
              given_up_at=case when $6 then coalesce(tcg.ebay_fee_checks.given_up_at, now()) end,
              updated_at=now()
        """,
        order_id, kind, reason[:500], attempts, backoff_hours(attempts), gave_up,
    )
    newly = gave_up and (prior is None or prior["given_up_at"] is None)
    return {"attempts": attempts, "gave_up": newly}


async def _record_refunds_seen_by_fee_pass(pool: Any, actor_user_id: UUID, order_id: UUID, ebay_order: Any,
                                           request_id: str) -> None:
    """A sale whose fee is not confirmed yet can already be refunded or cancelled on eBay. Never raises."""

    from .ebay_refunds import read_ebay_refunds, sync_ebay_refunds

    try:
        if read_ebay_refunds(ebay_order).any:
            outcome = await sync_ebay_refunds(pool, actor_user_id, order_id=order_id, ebay_order=ebay_order,
                                              request_id=request_id)
            log.info("EBAY_REFUND_AT_FEE_PASS order_id=%s status=%s", order_id, outcome["status"])
    except Exception as exc:  # noqa: BLE001 - the fee check goes on; the founder is alerted
        from .channel_alerts import EBAY_REFUND_NOT_RECORDED, raise_channel_alert

        log.error("EBAY_REFUND_AT_FEE_PASS_FAILED order_id=%s type=%s", order_id, type(exc).__name__)
        reference = str(ebay_order.get("orderId") or "") if isinstance(ebay_order, dict) else ""
        await raise_channel_alert(pool, EBAY_REFUND_NOT_RECORDED, reference, metadata={"order_id": str(order_id)})


async def reconcile_ebay_order_fees(
    pool: Any,
    actor_user_id: UUID,
    request_id: str | None = None,
    *,
    limit: int = 25,
    dry_run: bool = False,
    order_ids: list[UUID] | None = None,
    client: Any | None = None,
) -> dict[str, Any]:
    """Fill in the fee for eBay sales that do not have one yet.

    Reads each order once from eBay (read only) and records its fee. With
    ``dry_run`` it writes nothing and returns what it would record. With
    ``order_ids`` only those orders are considered (the backfill apply step),
    whatever their back-off. Safe to run repeatedly and concurrently.
    """

    from .channel_alerts import EBAY_FEE_NOT_RECORDED, raise_channel_alert

    request_id = request_id or f"ebay-fees:{uuid4()}"
    async with user_connection(pool, actor_user_id, request_id) as connection:
        await require_platform_admin(connection)
        tracked = await checks_table_ready(connection)
        orders = await connection.fetch(UNCONFIRMED_SQL if tracked else UNCONFIRMED_NEWEST_FIRST_SQL,
                                        order_ids, LOOKBACK_DAYS, limit)
    report: dict[str, Any] = {"dry_run": dry_run, "checked": len(orders), "recorded": 0, "would_record": 0,
                              "already_recorded": 0, "waiting": 0, "needs_review": 0, "fetch_failed": 0,
                              "given_up": 0, "recorded_minor": 0, "orders": []}
    if not orders:
        return report
    if client is None:
        try:
            client, _ = await seller_client(pool, get_settings())
        except (RuntimeError, ValueError):
            report["fetch_failed"] = len(orders)
            report["orders"] = [{"order_id": str(row["order_id"]), "order_number": row["order_number"],
                                 "status": "FETCH_FAILED", "reason": "eBay is not connected"} for row in orders]
            return report
    for row in orders:
        entry: dict[str, Any] = {"order_id": str(row["order_id"]), "order_number": row["order_number"],
                                 "placed_at": row["placed_at"], "line_count": row["line_count"]}
        try:
            ebay_order = await client.get_order(str(row["source_reference"]))
            try:
                # Fee first (eBay's figure, also on a part-refunded order), then
                # the refund, so the refund's fee rules see the recorded fee.
                result = await record_fee_for_order(pool, actor_user_id, order_id=row["order_id"],
                                                    ebay_order=ebay_order, request_id=request_id, dry_run=dry_run)
            finally:
                if not dry_run:
                    await _record_refunds_seen_by_fee_pass(pool, actor_user_id, row["order_id"], ebay_order,
                                                           request_id)
        except EbaySellApiError as exc:
            result = {"status": "FETCH_FAILED", "reason": "eBay could not be read; it will be tried again",
                      "retryable": bool(getattr(exc, "retryable", False))}
        except Exception as exc:  # noqa: BLE001 - one bad order must not stop the others
            log.error("EBAY_FEE_FAILED order_id=%s type=%s", row["order_id"], type(exc).__name__)
            result = {"status": "FETCH_FAILED", "reason": "Unexpected error; nothing was written for this order"}
        entry.update(result)
        report[_COUNT_KEYS[entry["status"]]] += 1
        if entry["status"] == "RECORDED":
            report["recorded_minor"] += int(entry["ebay_fee_minor"])
        if tracked and not dry_run:
            try:
                async with user_connection(pool, actor_user_id, request_id) as connection:
                    await require_platform_admin(connection)
                    check = await note_check(connection, row["order_id"], entry["status"],
                                             str(entry.get("reason") or ""))
                entry["attempts"] = check["attempts"]
                if check["gave_up"]:
                    report["given_up"] += 1
                    entry["given_up"] = True
                    await raise_channel_alert(pool, EBAY_FEE_NOT_RECORDED, str(row["source_reference"]), metadata={
                        "order_id": str(row["order_id"]), "order_number": row["order_number"],
                        "last_status": entry["status"], "reason": str(entry.get("reason") or ""),
                        "attempts": check["attempts"]})
            except Exception as exc:  # noqa: BLE001 - the marker must never undo the fee
                log.error("EBAY_FEE_CHECK_NOTE_FAILED order_id=%s type=%s", row["order_id"], type(exc).__name__)
        report["orders"].append(entry)
    return report


RECHECK_SQL = """
select o.id as order_id, o.source_reference, o.order_number
from tcg.orders o
join tcg.order_item_reconciliations rec on rec.order_id=o.id
left join tcg.ebay_fee_checks chk on chk.order_id=o.id
where o.source='EBAY'
  and chk.recheck_stopped_at is null
group by o.id, chk.order_id
having bool_and(rec.fees_reconciled_at is not null and rec.fees_source like 'EBAY_ORDER_TOTAL_MARKETPLACE_FEE:%')
   and count(*) = (select count(*) from tcg.order_items x where x.order_id=o.id)
   and min(rec.fees_reconciled_at) > now() - make_interval(days => $1)
   and coalesce(chk.next_recheck_at, min(rec.fees_reconciled_at) + make_interval(hours => $2)) <= now()
order by chk.last_rechecked_at nulls first, o.placed_at, o.id
limit $3
"""

_RECHECK_STOPS = {"CHANGED_AFTER_RELEASE", "REFUND_HANDLED"}
# ebay_fee_checks.recheck_status allows a fixed list (migration 20261202170000,
# applied). The refund outcomes added later are stored as their nearest
# allowed value; whether re-reading stops is decided from the outcome itself.
_STORED_RECHECK_STATUS = {"REFUND_RECORDED": "REFUND_HANDLED", "REFUND_NEEDS_REVIEW": "REVIEW"}


async def _recheck_lines(connection: Any, order_id: UUID) -> list[Any]:
    # Row lock on the order first: refunds.py locks it the same way, so a
    # refund and a re-read of the same order never interleave.
    await connection.execute("select 1 from tcg.orders where id=$1 for update", order_id)
    await connection.execute("select pg_advisory_xact_lock(hashtext($1))", str(order_id))
    return await connection.fetch(
        """
        select o.status as order_status, o.source_reference, oi.id as order_item_id, oi.owner_id,
               oi.net_sale_minor, l.ebay_line_item_id, rec.fees_source,
               (select coalesce(-sum(le.amount_minor),0)::bigint from tcg.financial_ledger_entries le
                 where le.order_item_id=oi.id and le.entry_type='PLATFORM_FEE') as fee_minor,
               (select count(*)::int from tcg.financial_ledger_entries le
                 where le.order_item_id=oi.id and le.source_key like 'ebay-fee-adjust:%') as adjustments,
               (select coalesce(sum(le.amount_minor),0)::bigint from tcg.financial_ledger_entries le
                 where le.order_item_id=oi.id
                   and le.entry_type in ('SALE_REVENUE','SHIPPING_REVENUE')) as gross_minor,
               exists(select 1 from tcg.financial_ledger_entries le
                       where le.source_key='release:' || oi.id::text || ':available') as released
        from tcg.orders o
        join tcg.order_items oi on oi.order_id=o.id
        left join tcg.ebay_order_item_links l on l.order_item_id=oi.id
        left join tcg.order_item_reconciliations rec on rec.order_item_id=oi.id
        where o.id=$1
        order by oi.id
        """,
        order_id,
    )


async def recheck_order_fee(connection: Any, *, order_id: UUID, ebay_order: Any) -> dict[str, Any]:
    """Compare eBay's current figure with what was recorded, inside the caller's transaction.

    Status: UNCHANGED, ADJUSTED (adjusting rows written), CHANGED_AFTER_RELEASE
    (nothing written; alert), REFUND_HANDLED (eBay's full refund recorded for
    every line and the fee reversed; re-reading stops), REFUND_RECORDED (a part
    refund recorded; re-reading goes on), REFUND_NEEDS_REVIEW (a refund eBay
    did not attribute; founder hold, see ebay_refunds.py), WAITING or REVIEW.
    ``reversals`` lists each line's reversal outcome.
    """

    rows = await _recheck_lines(connection, order_id)
    base: dict[str, Any] = {"order_id": str(order_id), "reversals": []}
    if not rows:
        return {**base, "status": "REVIEW", "reason": "Order not found"}
    ebay_order_id = str(rows[0]["source_reference"] or "")
    base["ebay_order_id"] = ebay_order_id
    if not isinstance(ebay_order, dict) or str(ebay_order.get("orderId") or "") != ebay_order_id:
        return {**base, "status": "REVIEW", "reason": "eBay order number does not match the recorded sale"}
    recorded = sum(int(row["fee_minor"]) for row in rows)
    app_status = rows[0]["order_status"]
    from .ebay_refunds import apply_ebay_refunds, read_ebay_refunds

    if ebay_refund_state(ebay_order) != "NONE" or read_ebay_refunds(ebay_order).any:
        # Record eBay's refund for every card on the order, whoever owns it
        # (ebay_refunds.py), with the fee given back; a refund that cannot be
        # put against a card holds the order's release for the founder.
        refund = await apply_ebay_refunds(connection, order_id=order_id, ebay_order=ebay_order)
        base["reversals"] = refund["reversals"]
        base["refund"] = {key: refund.get(key) for key in ("status", "reason", "state", "full", "writes")}
        if refund["status"] == "REVIEW":
            return {**base, "status": "REVIEW", "reason": refund["reason"]}
        if refund["status"] == "NEEDS_REVIEW":
            return {**base, "status": "REFUND_NEEDS_REVIEW", "reason": refund["reason"]}
        done = refund["full"] and all(r["status"] in {"REVERSED", "ALREADY_REVERSED", "KEPT_BY_EBAY", "NO_FEE"}
                                      for r in base["reversals"])
        return {**base, "status": "REFUND_HANDLED" if done else "REFUND_RECORDED",
                "ebay_fee_minor": fee_value_minor(ebay_order),
                "reason": ("eBay and Drop Rate both show the full refund" if done
                           else "eBay's part refund is recorded; the order is read again tomorrow")}
    fee = read_order_fee(ebay_order)
    if fee.status != "KNOWN":
        return {**base, "status": fee.status, "reason": fee.reason}
    new_total = recorded_fee_share(int(fee.amount_minor or 0), ebay_order,
                                   {str(row["ebay_line_item_id"] or "") for row in rows})
    if not new_total:
        return {**base, "status": "REVIEW",
                "reason": "eBay's fee could not be split between the recorded cards and the rest of the order"}
    base.update({"recorded_fee_minor": recorded, "ebay_fee_minor": new_total})
    if new_total == recorded:
        return {**base, "status": "UNCHANGED", "reason": "eBay's fee is unchanged"}
    if app_status != "PAID":
        return {**base, "status": "REVIEW", "reason": "eBay changed the fee on an order Drop Rate shows as refunded"}
    if any(not str(row["fees_source"] or "").startswith(f"{FEES_SOURCE}:") or row["ebay_line_item_id"] is None
           for row in rows):
        return {**base, "status": "REVIEW", "reason": "Not every line's fee came from eBay's order record"}
    if any(row["released"] for row in rows):
        return {**base, "status": "CHANGED_AFTER_RELEASE",
                "reason": "eBay changed its fee after the money was released; nothing was changed"}
    if new_total >= sum(int(row["gross_minor"]) for row in rows):
        return {**base, "status": "REVIEW", "reason": "eBay's fee is not less than what the buyer paid"}
    shares = allocate_minor(new_total, [int(row["net_sale_minor"]) for row in rows])
    lines = []
    for index, row in enumerate(rows):
        delta = shares[index] - int(row["fee_minor"])
        if delta:
            key = fee_adjust_key(ebay_order_id, row["ebay_line_item_id"], int(row["adjustments"]) + 1)
            await connection.execute(
                """
                insert into tcg.financial_ledger_entries(
                  owner_id,order_id,order_item_id,entry_type,amount_minor,
                  currency,funds_status,source_key,occurred_at,notes
                ) values($1,$2,$3,'PLATFORM_FEE',$4,'GBP','PENDING',$5,clock_timestamp(),$6)
                on conflict(source_key) do nothing
                """,
                row["owner_id"], order_id, row["order_item_id"], -delta, key, ADJUST_NOTE,
            )
            lines.append({"order_item_id": str(row["order_item_id"]), "change_minor": -delta, "source_key": key})
        await connection.execute(
            """update tcg.order_item_reconciliations
               set fees_source=$2, updated_at=clock_timestamp(), version=version+1
               where order_item_id=$1 and fees_source is distinct from $2""",
            row["order_item_id"], f"{FEES_SOURCE}:{new_total}",
        )
    return {**base, "status": "ADJUSTED", "lines": lines, "reason": "eBay changed its fee; difference recorded"}


async def recheck_recorded_fees(
    pool: Any,
    actor_user_id: UUID,
    request_id: str | None = None,
    *,
    limit: int = RECHECK_LIMIT,
    client: Any | None = None,
) -> dict[str, Any]:
    """Once a day for 30 days, read each recorded fee again from eBay (finding D). Needs the checks table."""

    from .channel_alerts import EBAY_FEE_CHANGED_AFTER_RELEASE, EBAY_REFUND_NOT_RECORDED, raise_channel_alert

    request_id = request_id or f"ebay-fee-recheck:{uuid4()}"
    report: dict[str, Any] = {"rechecked": 0, "unchanged": 0, "adjusted": 0, "changed_after_release": 0,
                              "refund_handled": 0, "refund_recorded": 0, "refund_needs_review": 0,
                              "refund_not_recorded": 0, "other": 0, "orders": []}
    async with user_connection(pool, actor_user_id, request_id) as connection:
        await require_platform_admin(connection)
        if not await checks_table_ready(connection):
            return report
        orders = await connection.fetch(RECHECK_SQL, RECHECK_FOR_DAYS, RECHECK_HOURS, limit)
    if not orders:
        return report
    if client is None:
        try:
            client, _ = await seller_client(pool, get_settings())
        except (RuntimeError, ValueError):
            return report
    for row in orders:
        report["rechecked"] += 1
        ebay_order: Any = None
        outcome: dict[str, Any] = {"status": "FETCH_FAILED", "reversals": []}
        try:
            ebay_order = await client.get_order(str(row["source_reference"]))
        except Exception as exc:  # noqa: BLE001 - tried again tomorrow
            log.warning("EBAY_FEE_RECHECK_FETCH_FAILED order_id=%s type=%s", row["order_id"], type(exc).__name__)
        try:
            async with user_connection(pool, actor_user_id, request_id) as connection:
                await require_platform_admin(connection)
                if ebay_order is not None:
                    outcome = await recheck_order_fee(connection, order_id=row["order_id"], ebay_order=ebay_order)
                stop = outcome["status"] in _RECHECK_STOPS
                await connection.execute(
                    """
                    insert into tcg.ebay_fee_checks(order_id,last_status,last_rechecked_at,next_recheck_at,
                                                    recheck_status,recheck_stopped_at)
                    values($1,'RECORDED',now(),now()+make_interval(hours => $2),$3,case when $4 then now() end)
                    on conflict(order_id) do update
                      set last_rechecked_at=now(),
                          next_recheck_at=now()+make_interval(hours => $2),
                          recheck_status=$3,
                          recheck_stopped_at=case when $4 then now() end,
                          updated_at=now()
                    """,
                    row["order_id"], RECHECK_HOURS,
                    _STORED_RECHECK_STATUS.get(outcome["status"], outcome["status"]), stop,
                )
        except Exception as exc:  # noqa: BLE001 - one bad order must not stop the others
            log.error("EBAY_FEE_RECHECK_FAILED order_id=%s type=%s", row["order_id"], type(exc).__name__)
            from .ebay_refunds import read_ebay_refunds

            if ebay_order is not None and (ebay_refund_state(ebay_order) != "NONE"
                                           or read_ebay_refunds(ebay_order).any):
                # Nothing was written (one transaction). eBay shows a refund
                # Drop Rate could not record: the founder must know now, and the
                # open alert holds the order's release. Tried again next pass.
                report["refund_not_recorded"] += 1
                await raise_channel_alert(pool, EBAY_REFUND_NOT_RECORDED, str(row["source_reference"]),
                                          metadata={"order_id": str(row["order_id"])})
            else:
                report["other"] += 1
            continue
        key = outcome["status"].lower()
        report[key if key in report else "other"] += 1
        report["orders"].append({"order_id": str(row["order_id"]), **outcome})
        reference = str(row["source_reference"])
        if outcome["status"] == "CHANGED_AFTER_RELEASE":
            await raise_channel_alert(pool, EBAY_FEE_CHANGED_AFTER_RELEASE, reference, metadata={
                "order_id": str(row["order_id"]), "recorded_fee_minor": outcome.get("recorded_fee_minor"),
                "ebay_fee_minor": outcome.get("ebay_fee_minor")})
        elif outcome["status"] == "REFUND_NOT_RECORDED":
            await raise_channel_alert(pool, EBAY_REFUND_NOT_RECORDED, reference,
                                      metadata={"order_id": str(row["order_id"])})
        for reversal in outcome.get("reversals") or []:
            await alert_after_reversal(pool, reversal)
    return report


def _system_actor(settings: Any) -> UUID | None:
    if not getattr(settings, "ebay_fee_recording_enabled", False):
        return None
    actor = getattr(settings, "catalogue_maintenance_actor_user_id", None)
    return UUID(str(actor)) if actor else None


async def run_ebay_fee_pass(pool: Any, actor_user_id: UUID) -> dict[str, int]:
    """Hourly stage (``funds_release.run_funds_release_loop``). Does nothing unless switched on."""

    if _system_actor(get_settings()) is None:
        return {}
    report = await reconcile_ebay_order_fees(pool, actor_user_id)
    counts = {key: int(value) for key, value in report.items() if key not in {"orders", "dry_run"}}
    recheck = await recheck_recorded_fees(pool, actor_user_id)
    counts.update({f"recheck_{key}": int(value) for key, value in recheck.items() if key != "orders"})
    # Refunds are watched for longer than the fee is re-read: until 90 days
    # after each line's money is released (ebay_refunds.watch_ebay_refunds).
    from .ebay_refunds import watch_ebay_refunds

    try:
        watch = await watch_ebay_refunds(pool, actor_user_id)
        counts.update({f"refund_watch_{key}": int(value) for key, value in watch.items()})
    except Exception as exc:  # noqa: BLE001 - logged; the next hour's bucket runs as usual
        log.error("EBAY_REFUND_WATCH_PASS_FAILED type=%s", type(exc).__name__)
    return counts


async def record_fee_after_notification(pool: Any, result: Any, ebay_order: Any) -> None:
    """Best effort, straight after an eBay sale is recorded. Never raises.

    The sale and the stock update are already committed; if the fee cannot be
    recorded now (eBay has none yet, or anything fails) the hourly pass does it.
    """

    try:
        actor = _system_actor(get_settings())
        if actor is None or not isinstance(result, dict) or not result.get("order_id"):
            return
        outcome = await record_fee_for_order(
            pool, actor, order_id=UUID(str(result["order_id"])), ebay_order=ebay_order,
            request_id=f"ebay-fees:{result['order_id']}")
        log.info("EBAY_FEE_AT_SALE order_id=%s status=%s", result["order_id"], outcome["status"])
    except Exception as exc:  # noqa: BLE001 - must never fail the sale notification
        log.error("EBAY_FEE_AT_SALE_FAILED type=%s", type(exc).__name__)


class EbayFeeBackfillApply(BaseModel):
    confirm: Literal["RECORD_EBAY_FEES"]
    order_ids: list[UUID] = Field(min_length=1, max_length=50)


@router.get("/backfill-report", dependencies=[Depends(require_platform_admin_request)])
async def ebay_fee_backfill_report(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    limit: int = Query(default=25, ge=1, le=50),
) -> dict:
    """Dry run: which recorded eBay sales have no fee, and what eBay says the fee is. Writes nothing."""

    return jsonable_encoder(await reconcile_ebay_order_fees(
        request.app.state.db_pool, user.user_id, request.state.request_id, limit=limit, dry_run=True))


@router.post("/backfill-apply", dependencies=[Depends(require_platform_admin_request)])
async def ebay_fee_backfill_apply(
    payload: EbayFeeBackfillApply,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    """Record the fee for the named eBay orders. Owner-approved step; run the report first."""

    return jsonable_encoder(await reconcile_ebay_order_fees(
        request.app.state.db_pool, user.user_id, request.state.request_id,
        limit=len(payload.order_ids), order_ids=payload.order_ids))
