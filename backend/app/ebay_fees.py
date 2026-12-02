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
LOOKBACK_DAYS = 120
APPLY_CONFIRMATION = "RECORD_EBAY_FEES"

# eBay payment states in which the fee total is final enough to record.
_PAID = "PAID"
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
    if payment != _PAID:
        return EbayOrderFee("REVIEW", None, "eBay shows a refund or failed payment on this order")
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
    dry_run: bool = False,
) -> dict[str, Any]:
    """Split one order's eBay fee across its sold lines inside the caller's transaction.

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
        for update of oi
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
    if rows[0]["order_status"] != "PAID":
        return review("The recorded order is refunded or cancelled")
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
                                     fee_minor=int(fee.amount_minor or 0), dry_run=dry_run)


UNCONFIRMED_SQL = """
select o.id as order_id, o.source_reference, o.order_number, o.placed_at, count(*)::int as line_count
from tcg.orders o
join tcg.order_items oi on oi.order_id=o.id
left join tcg.order_item_reconciliations rec on rec.order_item_id=oi.id
where o.source='EBAY'
  and rec.fees_reconciled_at is null
  and ($1::uuid[] is not null or o.placed_at > now() - make_interval(days => $2))
  and ($1::uuid[] is null or o.id = any($1::uuid[]))
group by o.id
order by o.placed_at, o.id
limit $3
"""

_COUNT_KEYS = {"RECORDED": "recorded", "WOULD_RECORD": "would_record", "ALREADY_RECORDED": "already_recorded",
               "WAITING": "waiting", "REVIEW": "needs_review", "NOT_FOUND": "needs_review",
               "FETCH_FAILED": "fetch_failed"}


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
    ``order_ids`` only those orders are considered (the backfill apply step).
    Safe to run repeatedly and concurrently.
    """

    request_id = request_id or f"ebay-fees:{uuid4()}"
    async with user_connection(pool, actor_user_id, request_id) as connection:
        await require_platform_admin(connection)
        orders = await connection.fetch(UNCONFIRMED_SQL, order_ids, LOOKBACK_DAYS, limit)
    report: dict[str, Any] = {"dry_run": dry_run, "checked": len(orders), "recorded": 0, "would_record": 0,
                              "already_recorded": 0, "waiting": 0, "needs_review": 0, "fetch_failed": 0,
                              "recorded_minor": 0, "orders": []}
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
            result = await record_fee_for_order(pool, actor_user_id, order_id=row["order_id"],
                                                ebay_order=ebay_order, request_id=request_id, dry_run=dry_run)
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
        report["orders"].append(entry)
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
    return {key: int(value) for key, value in report.items() if key not in {"orders", "dry_run"}}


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
