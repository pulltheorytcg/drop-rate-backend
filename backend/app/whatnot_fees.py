"""Record Whatnot's fees for every Whatnot sale, from Whatnot's financial report.

Where the figure comes from
---------------------------
Whatnot's order and order-item objects carry no fee. The only documented place
the fees appear is the seller financial report
(https://developers.whatnot.com/reports, "Financial report"): a CSV with one
``ORDER_EARNINGS`` row per sold item carrying ``commission_fee``,
``commission_tax``, ``processing_fee`` and ``processing_fee_tax``. The report is
requested with ``POST /reports``, built asynchronously and downloaded from a
presigned link; its data "can lag by up to 24 hours".

What is written
---------------
Exactly what ``ebay_fees.apply_order_fee`` writes for an eBay sale: one
``PLATFORM_FEE`` ledger row per sold line (negative, ``PENDING``, same owner,
order and order item as the sale) and ``order_item_reconciliations.fees_reconciled_at``
in the same transaction, which the 7-day release waits for. The source key
``whatnot-fee:<Whatnot order id>:<Whatnot order item id>`` is unique, and the
per-order advisory lock is the one every other fee writer takes, so a fee is
recorded once however often the pass runs.

Fail closed
-----------
A report row is matched to a sold line by the Whatnot order id AND the exact
SKU (the Drop Rate inventory code), never by title. A fee is only written when
the row is in pounds, is for one card, shows no seller coupon, its price equals
the recorded sale, and the fee is more than nothing and less than the sale.
Anything else writes nothing: the line stays "fees not confirmed" (so its money
is not released) and the founder gets ``WHATNOT_FEE_NOT_RECORDED``. Whether the
fee columns are positive or negative is not documented, so their size is used.

Not included: the cost of a Whatnot postage label (``SHIPPING_CHARGE`` rows) and
refunds (``ORDER_REFUND`` rows). Those are left for a person; see
docs/WHATNOT_CHANNEL.md.

Switched off unless ``TCG_WHATNOT_FEE_RECORDING_ENABLED`` and the stock sync
switch are both on: with either off this makes no query and no call. Nothing
here moves real money or changes anything on Whatnot.
"""
from __future__ import annotations

import asyncio
import csv
import io
import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID, uuid4

from .access_control import require_platform_admin
from .channel_alerts import WHATNOT_FEE_NOT_RECORDED, clear_channel_alert, raise_channel_alert
from .db import user_connection
from .settings import get_settings
from .whatnot_client import WhatnotApiError, whatnot_client

log = logging.getLogger(__name__)

FEES_SOURCE = "WHATNOT_FINANCIAL_REPORT"
FEE_NOTE = "Whatnot commission and payment processing fee for this sale, from Whatnot's financial report."
FEE_COLUMNS = ("commission_fee", "commission_tax", "processing_fee", "processing_fee_tax")
REQUIRED_COLUMNS = frozenset({"transaction_type", "order_id", "sku", "quantity_sold", "transaction_currency",
                              "original_item_price", "coupon_cost", "post_coupon_price", *FEE_COLUMNS})
LOOKBACK_DAYS = 120
# The report "can lag by up to 24 hours"; a sale still missing after this long is flagged.
ALERT_AFTER = timedelta(days=3)
REPORT_POLLS = 5
REPORT_POLL_SECONDS = 3.0

UNCONFIRMED_SQL = """
select o.id as order_id, o.source_reference as whatnot_order_id, o.placed_at,
       oi.id as order_item_id, oi.owner_id, oi.net_sale_minor,
       l.whatnot_order_item_id, il.sku
from tcg.orders o
join tcg.order_items oi on oi.order_id=o.id
join tcg.whatnot_order_item_links l on l.order_item_id=oi.id
join tcg.whatnot_inventory_links il on il.inventory_id=l.inventory_id
left join tcg.order_item_reconciliations rec on rec.order_item_id=oi.id
where o.source='WHATNOT' and o.status in ('PAID','PARTIALLY_REFUNDED')
  and rec.fees_reconciled_at is null
  and o.placed_at > now() - make_interval(days => $1)
order by o.placed_at, oi.id
limit $2
"""


def fee_source_key(whatnot_order_id: str, whatnot_order_item_id: str) -> str:
    return f"whatnot-fee:{whatnot_order_id}:{whatnot_order_item_id}"


def _minor(value: object) -> int:
    """Pence from a report number in major units; raises ValueError unless it is a whole number of pence."""

    try:
        amount = Decimal(str(value).strip())
    except (InvalidOperation, AttributeError) as exc:
        raise ValueError("not a number") from exc
    minor = amount * 100
    if not amount.is_finite() or minor != minor.to_integral_value():
        raise ValueError("not a whole number of pence")
    return int(minor)


def parse_report(text: str) -> dict[tuple[str, str], list[dict[str, str]]]:
    """ORDER_EARNINGS rows of the financial report CSV by (order id, SKU). Raises ValueError if unusable."""

    reader = csv.DictReader(io.StringIO(text))
    missing = REQUIRED_COLUMNS - set(reader.fieldnames or ())
    if missing:
        raise ValueError("Whatnot's financial report does not have the documented columns")
    rows: dict[tuple[str, str], list[dict[str, str]]] = {}
    for row in reader:
        if (row.get("transaction_type") or "").strip() != "ORDER_EARNINGS":
            continue
        key = ((row.get("order_id") or "").strip(), (row.get("sku") or "").strip())
        if all(key):
            rows.setdefault(key, []).append(row)
    return rows


def fee_from_row(row: dict[str, str], *, sale_minor: int) -> tuple[int | None, str]:
    """(fee in pence, "") for a row that can be trusted, else (None, reason)."""

    try:
        if (row.get("transaction_currency") or "").strip().upper() != "GBP":
            return None, "The report row is not in pounds"
        if _minor(row.get("quantity_sold")) != 100:
            return None, "The report row is not for exactly one card"
        if _minor(row.get("coupon_cost") or "0") != 0:
            return None, "A seller coupon was used on this sale"
        if (_minor(row.get("post_coupon_price")) != sale_minor
                or _minor(row.get("original_item_price")) != sale_minor):
            return None, "The price in Whatnot's report is not the recorded sale price"
        fee = sum(abs(_minor(row.get(column) or "0")) for column in FEE_COLUMNS)
    except ValueError:
        return None, "A figure in Whatnot's report could not be read"
    if fee <= 0:
        return None, "Whatnot's report shows no fee for this sale"
    if fee >= sale_minor:
        return None, "Whatnot's fee is not less than the sale price"
    return fee, ""


def _stamp(moment: datetime) -> str:
    # FinancialReportParameters.start_date / end_date pattern: YYYY-MM-DDTHH:MM:SS.mmmZ
    # https://developers.whatnot.com/api-reference/tag/reports-and-statements/post/reports
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def report_window(earliest_sale: datetime, now: datetime) -> tuple[str, str]:
    """Whole UTC days, so every pass on the same day asks for the same report run."""

    start = earliest_sale.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    end = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    return _stamp(start), _stamp(end)


async def _fetch_report(client: Any, start: str, end: str, sleep: Any) -> str | None:
    """The report CSV, or None while Whatnot is still building it (the next pass asks again)."""

    report = await client.request_financial_report(start=start, end=end)
    for _ in range(REPORT_POLLS):
        status = str(report.get("status") or "")
        if status == "completed" and report.get("report_url"):
            return await client.download_report(str(report["report_url"]))
        if status in {"failed", "cancelled"}:
            raise ValueError("Whatnot could not build the financial report")
        await sleep(REPORT_POLL_SECONDS)
        report = await client.get_report(str(report["id"]))
    return None


async def _write_order_fees(connection: Any, order_id: UUID, whatnot_order_id: str,
                            fees: dict[UUID, int]) -> str:
    """Write every line's fee for one order inside the caller's transaction. All lines or none."""

    await connection.execute("select pg_advisory_xact_lock(hashtext($1))", str(order_id))
    rows = await connection.fetch(
        """
        select o.source, o.status, o.source_reference, oi.id as order_item_id, oi.owner_id, oi.net_sale_minor,
               l.whatnot_order_item_id, rec.fees_reconciled_at,
               exists(select 1 from tcg.financial_ledger_entries le
                      where le.order_item_id=oi.id and le.entry_type='PLATFORM_FEE') as has_fee
        from tcg.orders o
        join tcg.order_items oi on oi.order_id=o.id
        left join tcg.whatnot_order_item_links l on l.order_item_id=oi.id
        left join tcg.order_item_reconciliations rec on rec.order_item_id=oi.id
        where o.id=$1
        order by oi.id
        for update of o
        """,
        order_id)
    if not rows or rows[0]["source"] != "WHATNOT" or str(rows[0]["source_reference"]) != whatnot_order_id:
        return "REVIEW"
    if any(row["fees_reconciled_at"] is not None or row["has_fee"] for row in rows):
        return "ALREADY_RECORDED"
    if rows[0]["status"] not in {"PAID", "PARTIALLY_REFUNDED"}:
        return "REVIEW"
    if {row["order_item_id"] for row in rows} != set(fees) or any(row["whatnot_order_item_id"] is None for row in rows):
        return "REVIEW"
    for row in rows:
        fee = fees[row["order_item_id"]]
        if fee <= 0 or fee >= int(row["net_sale_minor"]):
            return "REVIEW"
    for row in rows:
        fee = fees[row["order_item_id"]]
        await connection.execute(
            """
            insert into tcg.financial_ledger_entries(
              owner_id,order_id,order_item_id,entry_type,amount_minor,
              currency,funds_status,source_key,occurred_at,notes
            ) values($1,$2,$3,'PLATFORM_FEE',$4,'GBP','PENDING',$5,clock_timestamp(),$6)
            on conflict(source_key) do nothing
            """,
            row["owner_id"], order_id, row["order_item_id"], -fee,
            fee_source_key(whatnot_order_id, row["whatnot_order_item_id"]), FEE_NOTE)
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
            row["order_item_id"], order_id, row["owner_id"], f"{FEES_SOURCE}:{fee}")
    return "RECORDED"


async def reconcile_whatnot_order_fees(pool: Any, actor_user_id: UUID, *, client: Any | None = None,
                                       limit: int = 200, now: datetime | None = None,
                                       sleep: Any = asyncio.sleep) -> dict[str, int]:
    """Record the fee of every Whatnot sale that has none yet. Runs as a platform admin."""

    counts = {"lines": 0, "recorded": 0, "already_recorded": 0, "waiting": 0, "review": 0, "failed": 0}
    request_id = f"whatnot-fees:{uuid4()}"
    async with user_connection(pool, actor_user_id, request_id) as connection:
        await require_platform_admin(connection)
        lines = await connection.fetch(UNCONFIRMED_SQL, LOOKBACK_DAYS, limit)
    counts["lines"] = len(lines)
    if not lines:
        return counts  # nothing to ask Whatnot about: no call is made
    now = now or datetime.now(timezone.utc)
    start, end = report_window(min(line["placed_at"] for line in lines), now)
    try:
        text = await _fetch_report(client or whatnot_client(get_settings()), start, end, sleep)
        report = parse_report(text) if text is not None else None
    except (WhatnotApiError, ValueError) as exc:
        log.warning("WHATNOT_FEE_REPORT_FAILED reason=%s", getattr(exc, "reason", "INVALID_REPORT"))
        counts["failed"] = 1
        return counts
    if report is None:
        counts["waiting"] = len(lines)
        return counts

    orders: dict[UUID, list[Any]] = {}
    for line in lines:
        orders.setdefault(line["order_id"], []).append(line)
    for order_id, order_lines in orders.items():
        whatnot_order_id = str(order_lines[0]["whatnot_order_id"])
        fees: dict[UUID, int] = {}
        reason = ""
        missing = False
        for line in order_lines:
            rows = report.get((whatnot_order_id, str(line["sku"])), [])
            if not rows:
                missing = True
                continue
            if len(rows) > 1:
                reason = "Whatnot's report has more than one earnings row for this card"
                break
            fee, reason = fee_from_row(rows[0], sale_minor=int(line["net_sale_minor"]))
            if fee is None:
                break
            fees[line["order_item_id"]] = fee
        outcome = "REVIEW" if reason else "WAITING" if missing else None
        if outcome is None:
            try:
                async with user_connection(pool, actor_user_id, request_id) as connection:
                    await require_platform_admin(connection)
                    outcome = await _write_order_fees(connection, order_id, whatnot_order_id, fees)
            except Exception as exc:  # noqa: BLE001 - one order must not stop the others
                log.error("WHATNOT_FEE_WRITE_FAILED order_id=%s type=%s", order_id, type(exc).__name__)
                counts["failed"] += 1
                continue
        counts[outcome.lower()] += 1 if outcome in {"RECORDED", "ALREADY_RECORDED"} else len(order_lines)
        overdue = now - order_lines[0]["placed_at"] > ALERT_AFTER
        if outcome == "REVIEW" or (outcome == "WAITING" and overdue):
            await raise_channel_alert(pool, WHATNOT_FEE_NOT_RECORDED, whatnot_order_id,
                                      metadata={"order_id": str(order_id),
                                                "reason": reason or "Not in Whatnot's financial report yet"})
        elif outcome in {"RECORDED", "ALREADY_RECORDED"}:
            await clear_channel_alert(pool, WHATNOT_FEE_NOT_RECORDED, whatnot_order_id)
    return counts


def fee_recording_enabled(settings: Any) -> bool:
    return bool(getattr(settings, "whatnot_fee_recording_enabled", False)
                and getattr(settings, "whatnot_seller_sync_enabled", False)
                and getattr(settings, "whatnot_api_token", None))


async def run_whatnot_fee_pass(pool: Any, actor_user_id: UUID) -> dict[str, int]:
    """Hourly stage (``funds_release.run_funds_release_loop``). Does nothing unless switched on."""

    if not fee_recording_enabled(get_settings()):
        return {}
    return await reconcile_whatnot_order_fees(pool, actor_user_id)
