"""Record eBay refunds and cancellations for every card on the order, whoever owns it.

Why
---
Drop Rate sells its own and sellers' cards on one eBay account. ``refunds.py``
can only refund the caller's own lines, so before this module a refunded eBay
sale of a seller's card stayed a paid sale and its money would be released to
the seller 7 days after delivery unless someone acted on the
``EBAY_REFUND_NOT_RECORDED`` alert.

What eBay tells us (Sell Fulfillment ``getOrder``, ``sell.fulfillment`` scope
the connection already holds; nothing new is asked of eBay)
-------------------------------------------------------------------------
* ``orderPaymentStatus``: PAID, PENDING, FAILED, PARTIALLY_REFUNDED,
  FULLY_REFUNDED.
* ``cancelStatus.cancelState``: NONE_REQUESTED, IN_PROGRESS, CANCELED.
* ``paymentSummary.refunds[]``: order-level refunds, each with ``amount``,
  ``refundId``, ``refundDate`` and ``refundStatus`` (only REFUNDED is money
  that has gone back; PENDING is still being processed; FAILED did not happen).
* ``lineItems[].refunds[]``: refunds eBay puts against one line (``amount``,
  ``refundId``, ``refundDate``).

What is recorded (the conventions ``refunds.py`` and the Shopify refund
webhook already use)
--------------------
* Full refund or cancellation: every line is refunded in full, item and
  postage. Reference ``ebay:<eBay order>:full``.
* eBay names the line: the line is refunded up to eBay's total for it.
  Reference ``ebay:<eBay order>:<line>:to:<eBay's line total>``.
* A one-card order: an order-level refund can only belong to that card.
  Reference ``ebay:<eBay order>:order:to:<eBay's order total>``.
* Several cards and eBay does not say which: nothing is guessed. The founder
  gets a critical ``EBAY_REFUND_NEEDS_REVIEW`` item, written in the same
  transaction; while it is open the order is not released and its sellers are
  not paid out. It closes by itself once Drop Rate's refunds add up to eBay's.

For each refund: a ``tcg.refund_events`` row for the card part (owner, order,
order item, inventory), a ``REFUND`` ledger row (``refund:<item>:<reference>``;
the commission trigger gives back the commission), a ``SHIPPING_REFUND`` row
for any postage part (``ebay-shipping-refund:<item>:<reference>``), the
order's status, and the eBay fee given back by ``reverse_fee_after_refund``.
Money not yet released is taken from PENDING (so the line releases only what
is left, nothing if fully refunded); after release it comes off the seller's
AVAILABLE balance, and a balance that goes below zero raises
``SELLER_BALANCE_NEGATIVE`` (plan 16 WP-C5, as for Shopify).

A cancellation of a card Drop Rate has not posted puts the card back to
INSPECTION (never straight back on sale) and withdraws its channel links, as
``refunds.py`` does for a return. A refunded card that was posted keeps SOLD:
whether it comes back is not something eBay's order says.

Exactly once: every amount is a difference between eBay's running total and
what Drop Rate has already recorded for the line (by any route), written
under a reference made from that total, with the unique keys above, under the
order's row lock and advisory lock and every line's advisory lock, taken
before anything is decided (the same locks as the 7-day release, the fee pass
and ``refunds.py``). Order items and ledger rows are never row-locked
(production grants). A ``refunds.py`` refund event above the card's sale
price is postage and counts against postage. If Drop Rate has recorded more
for the order than eBay shows (for example the founder put a refund on one
card and eBay later names another), nothing more is written and the founder
hold opens. eBay documents ``paymentSummary.refunds`` as not including line
refunds, yet one refund can show in both; when the order and line totals are
both non-zero and differ, the lines eBay named are recorded and the order is
held.

When eBay is read: the order notification, the hourly fee pass (fee not yet
recorded), the daily fee re-read (30 days after the fee) and the refund watch
(``watch_ebay_refunds``: about once a day per order until 90 days after the
line's money is released), so a late refund is not left to the notification.

Nothing here moves real money or changes anything on eBay.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field

from .access_control import require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .channel_alerts import (
    EBAY_REFUND_NEEDS_REVIEW,
    EBAY_REFUND_NOT_RECORDED,
    dismissed_channel_alert_metadata,
    resolve_channel_alert_in_transaction,
    upsert_channel_alert_in_transaction,
)
from .db import user_connection
from .ebay_fees import (alert_after_reversal, ebay_refund_state, fee_value_minor, recorded_fee_share,
                        reverse_fee_after_refund)
from .finance import allocate_minor
from .funds_release import release_keys
from .settings import get_settings

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/finance/ebay/refunds", tags=["ebay-refunds"])

REFUND_NOTE = "eBay refund, from eBay's order record."
FOUNDER_NOTE = "eBay refund put against this card by the founder."
SHIPPING_NOTE = "eBay refund of the buyer's postage for this card."
RECORD_CONFIRMATION = "RECORD_EBAY_REFUND"


# --------------------------------------------------------------------------- reading eBay


@dataclass(frozen=True)
class EbayRefunds:
    """What eBay's order says about refunds. Amounts in pence."""

    state: str                      # NONE, PARTIAL or FULL
    cancelled: bool                 # cancelState CANCELED
    order_refunded_minor: int       # paymentSummary.refunds with refundStatus REFUNDED
    line_refunded_minor: dict[str, int] = field(default_factory=dict)  # lineItems[].refunds by lineItemId
    pending: bool = False           # a refund eBay is still processing
    problem: str | None = None      # unusable data: nothing is recorded, the founder is asked
    line_ids: frozenset[str] = frozenset()  # every line on eBay's order, recorded by Drop Rate or not

    @property
    def any(self) -> bool:
        return (self.state != "NONE" or self.order_refunded_minor > 0 or bool(self.line_refunded_minor)
                or self.pending or self.problem is not None)


def _gbp_minor(amount: Any) -> int | None:
    if not isinstance(amount, dict) or str(amount.get("currency") or "").upper() != "GBP":
        return None
    try:
        value = Decimal(str(amount.get("value")))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not value.is_finite() or value < 0:
        return None
    return int((value * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def read_ebay_refunds(order: Any) -> EbayRefunds:
    """Read refunds and cancellation from a getOrder response, failing closed on bad data."""

    if not isinstance(order, dict):
        return EbayRefunds("NONE", False, 0, problem="eBay order response is not an object")
    state = ebay_refund_state(order)
    cancel = order.get("cancelStatus")
    cancelled = isinstance(cancel, dict) and str(cancel.get("cancelState") or "") == "CANCELED"
    problem: str | None = None
    pending = False
    order_total = 0
    summary = order.get("paymentSummary")
    for refund in (summary.get("refunds") if isinstance(summary, dict) else None) or []:
        status = str(refund.get("refundStatus") or "").upper() if isinstance(refund, dict) else ""
        if status == "FAILED":
            continue
        if status == "PENDING":
            pending = True
            continue
        minor = _gbp_minor(refund.get("amount")) if isinstance(refund, dict) else None
        if status != "REFUNDED" or minor is None:
            problem = "eBay shows a refund Drop Rate cannot read (status, currency or amount)"
            continue
        order_total += minor
    lines: dict[str, int] = {}
    line_ids: set[str] = set()
    for line in order.get("lineItems") or []:
        if not isinstance(line, dict):
            continue
        line_id = str(line.get("lineItemId") or "").strip()
        if line_id:
            line_ids.add(line_id)
        for refund in line.get("refunds") or []:
            minor = _gbp_minor(refund.get("amount")) if isinstance(refund, dict) else None
            if not line_id or minor is None:
                problem = "eBay shows a line refund Drop Rate cannot read (line, currency or amount)"
                continue
            lines[line_id] = lines.get(line_id, 0) + minor
    if state == "NONE" and (order_total or lines):
        state = "PARTIAL"
    return EbayRefunds(state, cancelled, order_total, lines, pending, problem, frozenset(line_ids))


# --------------------------------------------------------------------------- planning (pure)


@dataclass(frozen=True)
class Line:
    order_item_id: UUID
    ebay_line_item_id: str | None
    item_remaining_minor: int       # net sale not yet refunded
    shipping_remaining_minor: int   # postage revenue not yet refunded

    @property
    def remaining_minor(self) -> int:
        return self.item_remaining_minor + self.shipping_remaining_minor


@dataclass(frozen=True)
class Write:
    order_item_id: UUID
    reference: str
    item_minor: int
    shipping_minor: int


@dataclass(frozen=True)
class Plan:
    writes: list[Write]
    hold_reason: str | None
    unattributed_minor: int = 0
    # The hold is about a refund that may belong to an item Drop Rate did not
    # record, so the founder can say so by dismissing it.
    may_be_elsewhere: bool = False


def _split(line: Line, amount: int) -> tuple[int, int] | None:
    """Card first, then postage. None if the amount does not fit what is left on the line."""

    item = min(amount, line.item_remaining_minor)
    shipping = amount - item
    if shipping > line.shipping_remaining_minor:
        return None
    return item, shipping


def plan_ebay_refunds(ebay_order_id: str, lines: list[Line], refunds: EbayRefunds,
                      recorded_minor: dict[UUID, int]) -> Plan:
    """Decide what to record. ``recorded_minor`` is what each line already has refunded (any route)."""

    if refunds.problem:
        return Plan([], refunds.problem)
    if not lines:
        return Plan([], "The recorded order has no cards")
    if refunds.state == "FULL":
        return Plan([Write(line.order_item_id, f"ebay:{ebay_order_id}:full", line.item_remaining_minor,
                           line.shipping_remaining_minor)
                     for line in lines if line.remaining_minor > 0], None)

    by_ebay_line = {line.ebay_line_item_id: line for line in lines if line.ebay_line_item_id}
    # Items on the same eBay order that Drop Rate does not manage (listed on eBay
    # by hand). A refund eBay names against one of them is not ours to record.
    others = refunds.line_ids - set(by_ebay_line)
    if any(line_id not in by_ebay_line and line_id not in others for line_id in refunds.line_refunded_minor):
        return Plan([], "eBay put a refund against a line Drop Rate did not record")
    order_total = refunds.order_refunded_minor
    line_total = sum(refunds.line_refunded_minor.values())
    # eBay documents OrderRefund (paymentSummary.refunds) as not including
    # line-item refunds (lineItems[].refunds), yet in practice the same refund
    # can show in both. When both are non-zero and differ, Drop Rate cannot tell
    # which total is right: line amounts eBay named are still recorded (true on
    # either reading), the rest is held for the founder.
    totals_disagree = order_total > 0 and line_total > 0 and order_total != line_total
    # The least eBay can mean on either reading.
    ebay_total = max(order_total, line_total) - sum(
        minor for line_id, minor in refunds.line_refunded_minor.items() if line_id in others)
    recorded = {line.order_item_id: int(recorded_minor.get(line.order_item_id, 0)) for line in lines}
    over = f"Drop Rate has recorded more refund on this order than eBay shows ({ebay_total / 100:.2f})"
    if sum(recorded.values()) > ebay_total:
        return Plan([], over)
    writes: list[Write] = []
    remaining = {line.order_item_id: line for line in lines}
    for line_id, total in sorted(refunds.line_refunded_minor.items()):
        if line_id in others:
            continue
        line = remaining[by_ebay_line[line_id].order_item_id]
        delta = total - recorded[line.order_item_id]
        if delta <= 0:
            continue
        split = _split(line, delta)
        if split is None:
            return Plan([], f"eBay refunded more on line {line_id} than Drop Rate has left to refund")
        writes.append(Write(line.order_item_id, f"ebay:{ebay_order_id}:{line_id}:to:{total}", *split))
        recorded[line.order_item_id] += delta
        remaining[line.order_item_id] = Line(line.order_item_id, line.ebay_line_item_id,
                                             line.item_remaining_minor - split[0],
                                             line.shipping_remaining_minor - split[1])
    if sum(recorded.values()) > ebay_total:
        # eBay names a card for a refund Drop Rate already put elsewhere (for
        # example the founder's route on another card): writing eBay's line
        # would count the money twice. Nothing is written; the founder decides.
        return Plan([], over)

    unattributed = ebay_total - sum(recorded.values())
    hold: str | None = None
    may_be_elsewhere = False
    if totals_disagree:
        hold = (f"eBay's order refunds ({order_total / 100:.2f}) and card refunds ({line_total / 100:.2f}) "
                "do not agree")
    elif unattributed > 0:
        if others:
            hold = (f"eBay refunded {unattributed / 100:.2f} without saying which item, and this order also has "
                    "items Drop Rate does not manage. If the refund was for one of those, dismiss this")
            may_be_elsewhere = True
        elif len(lines) == 1:
            line = remaining[lines[0].order_item_id]
            split = _split(line, unattributed)
            if split is None:
                return Plan([], "eBay refunded more than Drop Rate has left to refund on this order")
            writes.append(Write(line.order_item_id, f"ebay:{ebay_order_id}:order:to:{ebay_total}", *split))
            unattributed = 0
        else:
            hold = f"eBay refunded {unattributed / 100:.2f} without saying which card"
    if hold is None and refunds.pending:
        hold = "eBay shows a refund that is still being processed"
    if hold is None and refunds.state == "PARTIAL" and order_total == 0 and line_total == 0:
        hold = "eBay shows a part refund without an amount"
    return Plan(writes, hold, max(unattributed, 0), may_be_elsewhere)


# --------------------------------------------------------------------------- writing (caller's transaction)


LINES_SQL = """
select o.source, o.status as order_status, o.source_reference,
       oi.id as order_item_id, oi.owner_id, oi.inventory_id, oi.net_sale_minor,
       l.ebay_line_item_id, i.status as inventory_status,
       (select coalesce(sum(le.amount_minor),0)::bigint from tcg.financial_ledger_entries le
         where le.order_item_id=oi.id and le.entry_type='SHIPPING_REVENUE') as shipping_minor,
       (select coalesce(sum(re.amount_minor),0)::bigint from tcg.refund_events re
         where re.order_item_id=oi.id) as item_refunded_minor,
       (select coalesce(-sum(le.amount_minor),0)::bigint from tcg.financial_ledger_entries le
         where le.order_item_id=oi.id and le.entry_type='SHIPPING_REFUND') as shipping_refunded_minor,
       (select coalesce(-sum(le.amount_minor),0)::bigint from tcg.financial_ledger_entries le
         where le.order_item_id=oi.id and le.entry_type='PLATFORM_FEE') as fee_minor,
       exists(select 1 from tcg.order_item_fulfilments f where f.order_item_id=oi.id) as posted
from tcg.orders o
join tcg.order_items oi on oi.order_id=o.id
join tcg.inventory_items i on i.id=oi.inventory_id
left join tcg.ebay_order_item_links l on l.order_item_id=oi.id
where o.id=$1
order by oi.id
"""


async def _lock_order(connection: Any, order_id: UUID) -> None:
    # Same order row lock and advisory lock as refunds.py and the fee re-read.
    # Never order_items or ledger rows: the app may not lock those in production.
    await connection.execute("select 1 from tcg.orders where id=$1 for update", order_id)
    await connection.execute("select pg_advisory_xact_lock(hashtext($1))", str(order_id))


def _line(row: Any) -> Line:
    net = int(row["net_sale_minor"])
    item_refunded = int(row["item_refunded_minor"])
    # refunds.py lets one refund event cover the card and its postage
    # (net sale + postage revenue), so anything recorded above the card's sale
    # price was postage: it is counted against postage first, never refunded again.
    postage_in_refund_events = max(item_refunded - net, 0)
    return Line(row["order_item_id"], row["ebay_line_item_id"],
                max(net - item_refunded, 0),
                max(int(row["shipping_minor"]) - int(row["shipping_refunded_minor"]) - postage_in_refund_events, 0))


async def _write_refund(connection: Any, row: Any, order_id: UUID, ebay_order_id: str, write: Write, *,
                        return_to_stock: bool, note: str) -> dict[str, Any] | None:
    """One refund for one line. Returns what was written, or None if this reference was already recorded."""

    item_id = write.order_item_id
    # The 7-day release's per-line lock, so a release and a refund never interleave.
    await connection.execute("select pg_advisory_xact_lock(hashtext($1))", str(item_id))
    released = bool(await connection.fetchval(
        "select exists(select 1 from tcg.financial_ledger_entries where source_key=$1)", release_keys(item_id)[1]))
    bucket = "AVAILABLE" if released else "PENDING"
    written = {"order_item_id": str(item_id), "owner_id": str(row["owner_id"]), "reference": write.reference,
               "item_minor": 0, "shipping_minor": 0, "funds_status": bucket, "released": released,
               "returned_to_stock": False}
    if write.item_minor > 0:
        inserted = await connection.fetchval(
            """
            insert into tcg.refund_events(owner_id,order_id,order_item_id,inventory_id,source_reference,
                                          amount_minor,currency,return_to_stock,reason,occurred_at)
            values($1,$2,$3,$4,$5,$6,'GBP',$7,$8,clock_timestamp())
            on conflict(order_item_id,source_reference) do nothing
            returning id
            """,
            row["owner_id"], order_id, item_id, row["inventory_id"], write.reference, write.item_minor,
            return_to_stock, note)
        if inserted is None:
            return None
        await connection.execute(
            """
            insert into tcg.financial_ledger_entries(owner_id,order_id,order_item_id,entry_type,amount_minor,
              currency,funds_status,source_key,occurred_at,available_at,notes)
            values($1,$2,$3,'REFUND',$4,'GBP',$5::text,$6,clock_timestamp(),
                   case when $5::text='AVAILABLE' then clock_timestamp() end,$7)
            """,
            row["owner_id"], order_id, item_id, -write.item_minor, bucket,
            f"refund:{item_id}:{write.reference}", note)
        written["item_minor"] = write.item_minor
    if write.shipping_minor > 0:
        inserted = await connection.fetchval(
            """
            insert into tcg.financial_ledger_entries(owner_id,order_id,order_item_id,entry_type,amount_minor,
              currency,funds_status,source_key,occurred_at,available_at,notes)
            values($1,$2,$3,'SHIPPING_REFUND',$4,'GBP',$5::text,$6,clock_timestamp(),
                   case when $5::text='AVAILABLE' then clock_timestamp() end,$7)
            on conflict(source_key) do nothing
            returning 1
            """,
            row["owner_id"], order_id, item_id, -write.shipping_minor, bucket,
            f"ebay-shipping-refund:{item_id}:{write.reference}", SHIPPING_NOTE)
        if inserted:
            written["shipping_minor"] = write.shipping_minor
    if not written["item_minor"] and not written["shipping_minor"]:
        return None
    if return_to_stock and row["inventory_status"] == "SOLD":
        await _return_to_inspection(connection, row)
        written["returned_to_stock"] = True
    return written


async def _flag_if_negative(connection: Any, ebay_order_id: str, writes: list[dict[str, Any]]) -> None:
    """Plan 16 WP-C5, as for Shopify: a refund after release that leaves the owner owing money.

    Run after the fee reversal, so the alert shows the balance the owner is
    really left with. The open alert blocks that owner's automatic payout.
    """

    from .shopify_pipeline import _flag_negative_balance

    for written in writes:
        if written["released"]:
            await _flag_negative_balance(connection, owner_id=UUID(written["owner_id"]),
                                         order_reference=ebay_order_id,
                                         order_item_id=UUID(written["order_item_id"]),
                                         refund_minor=written["item_minor"] + written["shipping_minor"])


async def _return_to_inspection(connection: Any, row: Any) -> None:
    """A cancelled card that was never posted is back on the shelf: INSPECTION, never straight on sale."""

    await connection.execute("select set_config('tcg.allow_sold_return','on',true)")
    moved = await connection.fetchval(
        """update tcg.inventory_items set status='INSPECTION', version=version+1, updated_at=now()
           where id=$1 and owner_id=$2 and status='SOLD' returning id""",
        row["inventory_id"], row["owner_id"])
    if moved is None:
        raise RuntimeError("Inventory changed while recording the eBay cancellation")
    await connection.execute(
        """update tcg.shopify_inventory_links
           set sync_state='ARCHIVED', reserved_order_reference=null, reserved_line_reference=null,
               reserved_at=null, version=version+1, last_synced_at=clock_timestamp()
           where inventory_id=$1 and owner_id=$2 and sync_state in ('DRAFT','PUBLISHED','SOLD','ERROR')""",
        row["inventory_id"], row["owner_id"])
    await connection.execute(
        """update tcg.ebay_inventory_links
           set state='WITHDRAWN', withdrawal_reason='RETURN_TO_INSPECTION',
               withdrawn_at=coalesce(withdrawn_at,clock_timestamp()), last_error_code=null,
               version=version+1, updated_at=clock_timestamp()
           where inventory_id=$1 and owner_id=$2 and state in ('LIVE','SOLD','WITHDRAWN','ERROR')""",
        row["inventory_id"], row["owner_id"])


async def _settle_order_status(connection: Any, order_id: UUID) -> str | None:
    rows = await connection.fetch(LINES_SQL, order_id)
    lines = [_line(row) for row in rows]
    refunded_any = any(int(r["item_refunded_minor"]) or int(r["shipping_refunded_minor"]) for r in rows)
    if not refunded_any:
        return rows[0]["order_status"] if rows else None
    status = "REFUNDED" if all(line.remaining_minor == 0 for line in lines) else "PARTIALLY_REFUNDED"
    await connection.execute("update tcg.orders set status=$2, updated_at=now() where id=$1 and status<>$2",
                             order_id, status)
    return status


def _kept_fee_shares(rows: list[Any], ebay_order: Any, refunds: EbayRefunds) -> list[int | None]:
    """On a full refund eBay's fee is what it kept; trust it only if it went down (as the fee re-read did)."""

    recorded = sum(int(row["fee_minor"]) for row in rows)
    ebay_now = fee_value_minor(ebay_order) if refunds.state == "FULL" else None
    if ebay_now is not None:
        ebay_now = recorded_fee_share(ebay_now, ebay_order, {str(row["ebay_line_item_id"] or "") for row in rows})
    if ebay_now is None or ebay_now >= recorded:
        return [None] * len(rows)
    return list(allocate_minor(ebay_now, [max(int(row["fee_minor"]), 0) for row in rows]))


async def apply_ebay_refunds(connection: Any, *, order_id: UUID, ebay_order: Any,
                             actor_user_id: UUID | None = None) -> dict[str, Any]:
    """Record what eBay shows for one recorded eBay order, inside the caller's platform-admin transaction.

    Status: NO_REFUND (eBay shows none), RECORDED (rows written), ALREADY_RECORDED
    (eBay and Drop Rate agree, nothing new), NEEDS_REVIEW (founder hold open;
    rows eBay could attribute are still written) or REVIEW (not this order;
    nothing written). ``full`` is True once every line is fully refunded.
    Post-commit founder alerts for fee reversals: ``alert_after_reversal`` on
    each of ``reversals``.
    """

    if actor_user_id is None:
        actor_user_id = await connection.fetchval("select tcg.current_user_id()")
    await _lock_order(connection, order_id)
    rows = await connection.fetch(LINES_SQL, order_id)
    base: dict[str, Any] = {"order_id": str(order_id), "writes": [], "reversals": [], "full": False}
    if not rows or rows[0]["source"] != "EBAY":
        return {**base, "status": "REVIEW", "reason": "Not a recorded eBay order"}
    ebay_order_id = str(rows[0]["source_reference"] or "")
    base["ebay_order_id"] = ebay_order_id
    if not isinstance(ebay_order, dict) or str(ebay_order.get("orderId") or "") != ebay_order_id:
        return {**base, "status": "REVIEW", "reason": "eBay order number does not match the recorded sale"}
    refunds = read_ebay_refunds(ebay_order)
    if not refunds.any:
        return {**base, "status": "NO_REFUND", "reason": "eBay shows no refund"}

    # Every line's release lock (the 7-day release's own lock), in a fixed
    # order, before deciding anything: a release already running finishes
    # first and one starting now waits, so a hold decided here (even one that
    # writes no refund rows) is seen by the release's re-check under its lock.
    for item_id in sorted(str(row["order_item_id"]) for row in rows):
        await connection.execute("select pg_advisory_xact_lock(hashtext($1))", item_id)
    lines = [_line(row) for row in rows]
    recorded = {row["order_item_id"]: int(row["item_refunded_minor"]) + int(row["shipping_refunded_minor"])
                for row in rows}
    plan = plan_ebay_refunds(ebay_order_id, lines, refunds, recorded)
    by_item = {row["order_item_id"]: row for row in rows}
    touched: set[UUID] = set()
    for write in plan.writes:
        row = by_item[write.order_item_id]
        stock = refunds.state == "FULL" and refunds.cancelled and not row["posted"]
        written = await _write_refund(connection, row, order_id, ebay_order_id, write,
                                      return_to_stock=stock, note=REFUND_NOTE)
        if written is not None:
            base["writes"].append(written)
            touched.add(write.order_item_id)
    status_now = await _settle_order_status(connection, order_id)
    base["full"] = status_now == "REFUNDED"

    # Fee: every line that changed, and every line once eBay shows a full refund.
    kept = _kept_fee_shares(rows, ebay_order, refunds)
    for index, row in enumerate(rows):
        if row["order_item_id"] in touched or refunds.state == "FULL":
            bucket = next((w["funds_status"] for w in base["writes"]
                           if w["order_item_id"] == str(row["order_item_id"])), None)
            base["reversals"].append(await reverse_fee_after_refund(
                connection, order_item_id=row["order_item_id"], kept_fee_minor=kept[index], funds_status=bucket))

    await _flag_if_negative(connection, ebay_order_id, base["writes"])

    # The hold is written (or lifted) with the refunds, so it can never be lost.
    hold_reason = plan.hold_reason
    ebay_refunded = max(refunds.order_refunded_minor, sum(refunds.line_refunded_minor.values()))
    if hold_reason and plan.may_be_elsewhere:
        # Dismissed means "that refund was for an item Drop Rate does not manage".
        # It stands only while eBay and Drop Rate show the same amounts.
        dismissed = await dismissed_channel_alert_metadata(connection, EBAY_REFUND_NEEDS_REVIEW, ebay_order_id)
        if dismissed is not None and (dismissed.get("reason"), dismissed.get("unattributed_minor"),
                                      dismissed.get("ebay_refunded_minor")) == (
                hold_reason, plan.unattributed_minor, ebay_refunded) and not refunds.pending:
            hold_reason = None
    if hold_reason:
        await upsert_channel_alert_in_transaction(connection, EBAY_REFUND_NEEDS_REVIEW, ebay_order_id, metadata={
            "order_id": str(order_id), "reason": hold_reason, "unattributed_minor": plan.unattributed_minor,
            "ebay_refunded_minor": ebay_refunded,
            "ebay_order_refunds_minor": refunds.order_refunded_minor,
            "ebay_line_refunds_minor": sum(refunds.line_refunded_minor.values()),
            "drop_rate_refunded_minor": sum(recorded.values()),
            "owner_ids": sorted({str(row["owner_id"]) for row in rows}),
            "order_item_ids": [str(row["order_item_id"]) for row in rows]})
    else:
        await resolve_channel_alert_in_transaction(connection, EBAY_REFUND_NEEDS_REVIEW, ebay_order_id,
                                                   actor_user_id)
    # Drop Rate now has eBay's refund (or a founder hold instead of the bare alert).
    await resolve_channel_alert_in_transaction(connection, EBAY_REFUND_NOT_RECORDED, ebay_order_id, actor_user_id)

    if hold_reason:
        status, reason = "NEEDS_REVIEW", hold_reason
    elif base["writes"]:
        status, reason = "RECORDED", "eBay's refund recorded"
    else:
        status, reason = "ALREADY_RECORDED", "eBay and Drop Rate show the same refunds"
    return {**base, "status": status, "reason": reason, "state": refunds.state}


async def sync_ebay_refunds(pool: Any, actor_user_id: UUID, *, order_id: UUID, ebay_order: Any,
                            request_id: str) -> dict[str, Any]:
    """Own transaction, as a platform admin; founder fee alerts after commit."""

    async with user_connection(pool, actor_user_id, request_id) as connection:
        await require_platform_admin(connection)
        outcome = await apply_ebay_refunds(connection, order_id=order_id, ebay_order=ebay_order,
                                           actor_user_id=actor_user_id)
    for reversal in outcome.get("reversals") or []:
        await alert_after_reversal(pool, reversal)
    return outcome


def _actor() -> UUID | None:
    actor = getattr(get_settings(), "catalogue_maintenance_actor_user_id", None)
    return UUID(str(actor)) if actor else None


async def record_refunds_after_notification(pool: Any, result: Any, ebay_order: Any) -> None:
    """Best effort after an eBay order notification (new or replayed). Never raises.

    The daily re-read (``ebay_fees.recheck_recorded_fees``) does the same work
    and raises ``EBAY_REFUND_NOT_RECORDED`` if it still cannot.
    """

    try:
        actor = _actor()
        if actor is None or not isinstance(result, dict) or not result.get("order_id"):
            return
        if not read_ebay_refunds(ebay_order).any:
            return
        outcome = await sync_ebay_refunds(pool, actor, order_id=UUID(str(result["order_id"])),
                                          ebay_order=ebay_order, request_id=f"ebay-refunds:{result['order_id']}")
        log.info("EBAY_REFUND_AT_NOTIFICATION order_id=%s status=%s", result["order_id"], outcome["status"])
    except Exception as exc:  # noqa: BLE001 - must never fail the order notification
        log.error("EBAY_REFUND_AT_NOTIFICATION_FAILED type=%s", type(exc).__name__)


# --------------------------------------------------------------------------- daily refund watch

# How long eBay orders are read for refunds, independent of the fee re-read
# (which stops 30 days after the fee was recorded). eBay's Money Back
# Guarantee lets a buyer open a request up to 30 days after the (estimated)
# delivery date, or for the seller's return period if longer (up to 60 days),
# and the refund follows the item's return and any case eBay steps into.
# Money is released 7 days after delivery, so watching until 90 days after
# release (97 days after delivery) covers a 60-day return window plus return
# postage, the seller's response time and an eBay case. A line not released
# yet is watched while its order is under 180 days old (undelivered or held
# orders); anything later is left to the order notification.
REFUND_WATCH_AFTER_RELEASE_DAYS = 90
REFUND_WATCH_UNRELEASED_DAYS = 180
# Each order is read about once a day: the hourly pass takes the orders whose
# id falls in the current hour's bucket. Reading an order is one getOrder call.
REFUND_WATCH_BUCKETS = 24
REFUND_WATCH_LIMIT = 200

WATCH_SQL = """
select o.id as order_id, o.source_reference
from tcg.orders o
where o.source='EBAY'
  and o.source_reference is not null
  and o.status not in ('REFUNDED','CANCELLED')
  and ($1::int is null or mod(hashtext(o.id::text)::bigint + 2147483648, $2::int) = $1::int)
  and exists (
    select 1 from tcg.order_items oi
    left join tcg.financial_ledger_entries rel on rel.source_key = 'release:' || oi.id::text || ':available'
    where oi.order_id=o.id
      and ((rel.source_key is null and o.placed_at > now() - make_interval(days => $3))
           or rel.created_at > now() - make_interval(days => $4)))
order by o.placed_at, o.id
limit $5
"""


async def watch_ebay_refunds(pool: Any, actor_user_id: UUID, request_id: str | None = None, *,
                             client: Any | None = None, bucket: int | None = -1,
                             limit: int = REFUND_WATCH_LIMIT) -> dict[str, int]:
    """Read eBay orders still inside the refund window and record any refund (hourly stage, one bucket).

    ``bucket`` -1 (default) is the current UTC hour; None reads every order
    in the window (tests, founder tools). A refund that cannot be recorded
    raises ``EBAY_REFUND_NOT_RECORDED`` (holds the release); a read that fails
    is tried again tomorrow. Read only on eBay.
    """

    from datetime import datetime, timezone

    from .channel_alerts import raise_channel_alert

    if bucket == -1:
        bucket = datetime.now(timezone.utc).hour % REFUND_WATCH_BUCKETS
    request_id = request_id or f"ebay-refund-watch:{bucket}"
    report = {"checked": 0, "no_refund": 0, "recorded": 0, "already_recorded": 0, "needs_review": 0,
              "not_recorded": 0, "fetch_failed": 0}
    async with user_connection(pool, actor_user_id, request_id) as connection:
        await require_platform_admin(connection)
        orders = await connection.fetch(WATCH_SQL, bucket, REFUND_WATCH_BUCKETS, REFUND_WATCH_UNRELEASED_DAYS,
                                        REFUND_WATCH_AFTER_RELEASE_DAYS, limit)
    if not orders:
        return report
    if client is None:
        from .ebay_seller_connection import seller_client

        try:
            client, _ = await seller_client(pool, get_settings())
        except (RuntimeError, ValueError):
            report["fetch_failed"] = len(orders)
            return report
    for row in orders:
        report["checked"] += 1
        try:
            ebay_order = await client.get_order(str(row["source_reference"]))
        except Exception as exc:  # noqa: BLE001 - read again tomorrow
            report["fetch_failed"] += 1
            log.warning("EBAY_REFUND_WATCH_FETCH_FAILED order_id=%s type=%s", row["order_id"], type(exc).__name__)
            continue
        if not read_ebay_refunds(ebay_order).any:
            report["no_refund"] += 1
            continue
        try:
            outcome = await sync_ebay_refunds(pool, actor_user_id, order_id=row["order_id"], ebay_order=ebay_order,
                                              request_id=request_id)
        except Exception as exc:  # noqa: BLE001 - one order must not stop the others; the founder is alerted
            log.error("EBAY_REFUND_WATCH_FAILED order_id=%s type=%s", row["order_id"], type(exc).__name__)
            report["not_recorded"] += 1
            await raise_channel_alert(pool, EBAY_REFUND_NOT_RECORDED, str(row["source_reference"]),
                                      metadata={"order_id": str(row["order_id"])})
            continue
        key = {"RECORDED": "recorded", "ALREADY_RECORDED": "already_recorded",
               "NO_REFUND": "no_refund"}.get(outcome["status"], "needs_review")
        report[key] += 1
    return report


# --------------------------------------------------------------------------- founder route


class EbayRefundForCard(BaseModel):
    confirm: Literal["RECORD_EBAY_REFUND"]
    order_item_id: UUID
    amount_minor: int = Field(gt=0)
    reference: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9._:-]+$")


@router.post("/record-for-card", status_code=201, dependencies=[Depends(require_platform_admin_request)])
async def record_ebay_refund_for_card(
    payload: EbayRefundForCard,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    """Put part of an eBay refund against one card, whoever owns it (closes EBAY_REFUND_NEEDS_REVIEW).

    For refunds eBay did not attribute. The amount is taken from the card
    first, then its postage, and cannot exceed what is left on that card. The
    hold closes on the next read of the order once Drop Rate's refunds add up
    to eBay's (tried straight away if eBay is reachable).
    """

    pool = request.app.state.db_pool
    async with user_connection(pool, user.user_id, request.state.request_id) as connection:
        await require_platform_admin(connection)
        order_id = await connection.fetchval(
            "select order_id from tcg.order_items where id=$1", payload.order_item_id)
        if order_id is None:
            raise HTTPException(status_code=404, detail="Order item not found")
        await _lock_order(connection, order_id)
        rows = await connection.fetch(LINES_SQL, order_id)
        row = next((r for r in rows if r["order_item_id"] == payload.order_item_id), None)
        if row is None or row["source"] != "EBAY":
            raise HTTPException(status_code=422, detail="This is not a card on a recorded eBay order")
        split = _split(_line(row), payload.amount_minor)
        if split is None:
            raise HTTPException(status_code=422, detail="Refund exceeds what is left to refund on this card")
        written = await _write_refund(
            connection, row, order_id, str(row["source_reference"]),
            Write(payload.order_item_id, f"ebay-founder:{payload.reference}", *split),
            return_to_stock=False, note=FOUNDER_NOTE)
        if written is None:
            raise HTTPException(status_code=409, detail="This refund reference has already been recorded")
        status_now = await _settle_order_status(connection, order_id)
        reversal = await reverse_fee_after_refund(connection, order_item_id=payload.order_item_id,
                                                  funds_status=written["funds_status"])
        await _flag_if_negative(connection, str(row["source_reference"]), [written])
    await alert_after_reversal(pool, reversal)
    resync: dict[str, Any] | None = None
    try:
        from .ebay_seller_connection import seller_client

        client, _ = await seller_client(pool, get_settings())
        ebay_order = await client.get_order(str(row["source_reference"]))
        resync = await sync_ebay_refunds(pool, user.user_id, order_id=order_id, ebay_order=ebay_order,
                                         request_id=request.state.request_id)
    except Exception as exc:  # noqa: BLE001 - the refund is recorded; the daily re-read checks again
        log.warning("EBAY_REFUND_RESYNC_FAILED order_id=%s type=%s", order_id, type(exc).__name__)
    return jsonable_encoder({"refund": written, "order_status": status_now, "ebay_fee": reversal,
                             "ebay_check": resync and {"status": resync["status"], "reason": resync["reason"]}})
