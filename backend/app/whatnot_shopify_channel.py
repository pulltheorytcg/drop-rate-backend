"""Whatnot sales through Whatnot's own Shopify sales-channel app (owner decision 4 Dec 2026).

With Whatnot's Shopify app a Whatnot sale arrives as an ordinary Shopify
order, so the Shopify webhooks already mark the card sold, end the eBay
listing and record refunds. This module adds the two things Shopify cannot
tell us by itself.

Channel
-------
The order keeps ``orders.source='SHOPIFY'`` (the integration it came through,
which the refund, cancel, fulfilment and label paths look it up by), and
``orders.sales_channel='WHATNOT'`` records where the buyer bought. The rule is
a table, ``tcg.sales_channel_identifiers``, of exact identifiers Shopify puts
on the order: the REST/webhook ``app_id`` ("The ID of the app that created the
order", https://shopify.dev/docs/api/admin-rest/latest/resources/order) or
``source_name``. A founder adds rows; no code change is needed. Shopify does
not document which values Whatnot's app uses, so the table starts empty and
every order's ``source_name`` and ``app_id`` are stored on the order and
logged (``SHOPIFY_ORDER_ORIGIN``) so the first real Whatnot order can be read
off. The channel is never guessed from a title, a tag or anything else. An
order matching no row (or rows naming different channels) is an ordinary
Shopify order, exactly as before.

Adding an identifier also marks earlier orders from that origin as Whatnot,
but only while none of their lines has a fee recorded or confirmed; any other
match is listed for the founder and left unchanged.

Unknown and test origins (held)
-------------------------------
An order whose ``app_id`` is neither the Online Store's (``580111``, the app
Shopify names "Online Store", source_name ``web``) nor in the identifier table
is not silently treated as a shop sale. It is recorded as usual (the card is
marked sold, so it can never sell twice), its origin is logged at warning, and
a founder Action Required item is opened in the same transaction:

* ``SHOPIFY_TEST_ORDER`` for an order created by a known test or tooling app
  (``TEST_APP_IDS``: the "Shopify Claude Connector App" an assistant uses to
  create orders through the Shopify connector) or one Shopify itself marks
  ``test``. It is a test, never a real sale: the founder cancels it in Shopify
  with restock, which puts the card back on sale and reverses its money.
* ``SHOPIFY_ORDER_ORIGIN_UNKNOWN`` for any other app. An order naming no app
  at all (or an unusable value) stays an ordinary order, logged as before.

While either item is open the order is held: the Shopify fee import skips it
(``sale_reconciliation``) and the manual import refuses it (``finance``), so
``fees_reconciled_at`` stays empty and the 7-day release waits; both codes are
also in ``channel_alerts.ORDER_HOLD_CODES``, which holds the release directly
(so the money never becomes available to pay out). The founder resolves the item once the order is
checked (an ordinary sale then proceeds normally), or adds the app as a Whatnot
identifier, which marks the order Whatnot and closes the item. If the item
could not be written with the order, the fee import opens it before it would
import anything (:func:`origin_hold_state`).

Fee and payout
--------------
Whatnot's fee is not in the Shopify order. A Whatnot line is skipped by the
automatic Shopify fee import (``sale_reconciliation``) and refused by the
manual one (``finance``), so ``fees_reconciled_at`` stays empty and the 7-day
release (``funds_release``) waits, as it waits for an eBay fee. A founder
records the fee with :func:`record_fee`: one ``PLATFORM_FEE`` ledger row keyed
``whatnot-shopify-fee:<order item id>`` (unique, so it cannot be entered
twice) and ``fees_reconciled_at`` in the same transaction, after which release
proceeds normally. Both writes are audited by the existing finance triggers.

A full refund of a Whatnot line gives the recorded fee back once
(``whatnot-shopify-fee-reversal:<order item id>``), as an eBay fee is, so the
seller is never charged a fee on a sale that was undone. Nothing here moves
real money or calls Whatnot or Shopify.
"""
from __future__ import annotations

import logging
import re
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field

from .access_control import require_business_founder
from .auth import AuthenticatedUser, require_user
from .channel_alerts import (
    ORIGIN_HOLD_CODES,
    SHOPIFY_ORDER_ORIGIN_UNKNOWN,
    SHOPIFY_TEST_ORDER,
    resolve_channel_alert_in_transaction,
    upsert_channel_alert_in_transaction,
)
from .db import user_connection

log = logging.getLogger(__name__)

WHATNOT = "WHATNOT"
FIELDS = ("source_name", "app_id")
FEE_SOURCE = "FOUNDER_WHATNOT_FEE"
FEE_NOTE = "Whatnot fee for this sale, entered by a founder"
REVERSAL_NOTE = "Whatnot fee given back: the sale was refunded in full."
OPEN_STATUSES = ("PAID", "PARTIALLY_REFUNDED")
_APP_ID = re.compile(r"^[1-9][0-9]{0,19}$")
# Shopify's own Online Store app: every order placed on the Drop Rate shop carries it
# (read from orders #1001-#1004 in Shopify admin, 4 Dec 2026).
ONLINE_STORE_APP_ID = "580111"
ONLINE_STORE_SOURCE_NAME = "web"
# Apps that create test orders, never real sales. 341262598145 is the "Shopify Claude
# Connector App" (order #1005, 3 Dec 2026, was created through it).
TEST_APP_IDS = {"341262598145": "Shopify Claude Connector App"}
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


# Railway can deploy this code before migration 20261204170000 is applied. Until then
# every read uses SALES_CHANNEL_OF_O (null when the column does not exist yet), new
# orders are written exactly as before, and the founder routes answer 503.
SALES_CHANNEL_OF_O = "(select to_jsonb(sc)->>'sales_channel' from tcg.orders sc where sc.id=o.id)"
_ready = False


async def channel_ready(connection: Any) -> bool:
    """True once the migration is applied (remembered; asked again until then)."""

    global _ready
    if not _ready:
        _ready = await connection.fetchval("select to_regclass('tcg.sales_channel_identifiers') is not null") is True
    return _ready


async def _require_ready(connection: Any) -> None:
    if not await channel_ready(connection):
        raise HTTPException(status_code=503, detail="Whatnot sales tracking is not set up in the database yet")


def fee_key(order_item_id: UUID | str) -> str:
    return f"whatnot-shopify-fee:{order_item_id}"


def fee_reversal_key(order_item_id: UUID | str) -> str:
    return f"whatnot-shopify-fee-reversal:{order_item_id}"


def order_origin(payload: Any) -> dict[str, str | None]:
    """The order's ``source_name`` and ``app_id`` as Shopify sent them, or None when absent or unusable."""

    payload = payload if isinstance(payload, dict) else {}
    source_name = payload.get("source_name")
    if isinstance(source_name, str):
        source_name = source_name.strip()
        if not source_name or len(source_name) > 200 or _CONTROL.search(source_name):
            source_name = None
    else:
        source_name = None
    app_id = payload.get("app_id")
    if isinstance(app_id, bool) or not isinstance(app_id, (int, str)):
        app_id = None
    else:
        app_id = str(app_id).strip()
        if not _APP_ID.match(app_id):
            app_id = None
    return {"source_name": source_name, "app_id": app_id}


CHANNEL_SQL = """
select distinct channel from tcg.sales_channel_identifiers
where (field='source_name' and $1::text is not null and lower(value)=lower($1::text))
   or (field='app_id' and $2::text is not null and value=$2::text)
"""


async def channel_for_order(connection: Any, payload: Any, order_reference: str) -> tuple[str | None, dict]:
    """(sales channel or None for an ordinary Shopify order, origin). Logs every order's origin."""

    origin = order_origin(payload)
    channels: list[str] = []
    if origin["source_name"] or origin["app_id"]:
        channels = [row["channel"] for row in await connection.fetch(
            CHANNEL_SQL, origin["source_name"], origin["app_id"])]
    channel = channels[0] if len(channels) == 1 else None
    if len(channels) > 1:
        log.warning("SHOPIFY_ORDER_ORIGIN_CONFLICT order=%s channels=%s: treated as an ordinary Shopify order",
                    order_reference, ",".join(sorted(channels)))
    # In our own words, every order, so the first Whatnot order's identifiers can be read off.
    log.info("SHOPIFY_ORDER_ORIGIN order=%s source_name=%r app_id=%s channel=%s recognised=%s",
             order_reference, origin["source_name"], origin["app_id"], channel or "SHOPIFY",
             "yes" if channel else "no")
    return channel, origin


# --------------------------------------------------------------------------- origin hold


def origin_hold_code(origin: dict[str, str | None], channel: str | None, *, test: bool = False) -> str | None:
    """The Action Required code that holds this order, or None for a shop sale or a known channel."""

    if test:
        return SHOPIFY_TEST_ORDER
    app_id = origin.get("app_id")
    if app_id in TEST_APP_IDS:
        return SHOPIFY_TEST_ORDER
    if channel is not None or app_id is None or app_id == ONLINE_STORE_APP_ID:
        # No app named at all (or an unusable value, stored as nothing) is logged as before and
        # stays an ordinary order: Shopify names the creating app on every order it sends.
        return None
    return SHOPIFY_ORDER_ORIGIN_UNKNOWN


def _hold_metadata(order_id: Any, order_number: str | None, origin: dict[str, str | None]) -> dict[str, Any]:
    app_id = origin.get("app_id")
    return {"order_id": str(order_id), "order_number": order_number,
            "origin_source_name": origin.get("source_name"), "origin_app_id": app_id,
            "origin_app_name": TEST_APP_IDS.get(app_id or "")}


async def hold_order_origin(connection: Any, *, code: str, order_id: Any, order_reference: str,
                            order_number: str | None, origin: dict[str, str | None]) -> bool:
    """Open the hold inside the order's transaction (savepoint). Never raises: the order must be recorded.

    If it cannot be written, the fee import opens it later (:func:`origin_hold_state`).
    """

    log.warning("SHOPIFY_ORDER_ORIGIN_HELD order=%s source_name=%r app_id=%s code=%s",
                order_reference, origin.get("source_name"), origin.get("app_id"), code)
    try:
        async with connection.transaction():
            await upsert_channel_alert_in_transaction(
                connection, code, order_reference, metadata=_hold_metadata(order_id, order_number, origin))
        return True
    except Exception as exc:  # noqa: BLE001 - a failed alert must never stop the sale being recorded
        log.error("SHOPIFY_ORDER_ORIGIN_HOLD_NOT_RAISED order=%s code=%s type=%s",
                  order_reference, code, type(exc).__name__)
        return False


HOLD_STATUS_SQL = """
select status from tcg.action_required_items
where dedupe_key=$1 and code=$2
order by updated_at desc limit 1
"""


async def origin_hold_state(connection: Any, *, order_id: Any, order_reference: str, order_number: str | None,
                            source_name: str | None, app_id: str | None) -> str:
    """HELD or CLEAR for a recorded Shopify order with no sales channel. Runs as a platform admin.

    Opens the hold if the order's webhook could not (and never reopens one a founder closed).
    Orders with no app recorded (including those from before origins were stored) are CLEAR.
    """

    origin = {"source_name": source_name, "app_id": app_id}
    code = origin_hold_code(origin, None)
    if code is None:
        return "CLEAR"
    status = await connection.fetchval(HOLD_STATUS_SQL, f"{code.lower()}:{order_reference}", code)
    if status is None:
        log.warning("SHOPIFY_ORDER_ORIGIN_HELD order=%s source_name=%r app_id=%s code=%s raised_by=fee_import",
                    order_reference, source_name, app_id, code)
        await upsert_channel_alert_in_transaction(
            connection, code, order_reference, metadata=_hold_metadata(order_id, order_number, origin))
        return "HELD"
    return "HELD" if status == "OPEN" else "CLEAR"


OPEN_HOLD_SQL = """
select exists(select 1 from tcg.action_required_items a
              where a.status='OPEN' and a.code = any($1::text[]) and a.metadata->>'order_id' = $2)
"""


async def order_origin_held(connection: Any, order_id: Any) -> bool:
    """True while an unknown-origin or test-order hold is open for the order."""

    return bool(await connection.fetchval(OPEN_HOLD_SQL, list(ORIGIN_HOLD_CODES), str(order_id)))


# --------------------------------------------------------------------------- fee


async def _lock(connection: Any, order_id: UUID, order_item_id: UUID) -> None:
    # The order lock every fee writer takes, then the per-item lock the release and refunds take.
    await connection.execute("select pg_advisory_xact_lock(hashtext($1))", str(order_id))
    await connection.execute("select pg_advisory_xact_lock(hashtext($1))", str(order_item_id))


LINE_SQL = """
select o.id as order_id, o.source, o.sales_channel, o.status as order_status, o.order_number,
       oi.owner_id, oi.net_sale_minor, rec.fees_reconciled_at,
       (select le.amount_minor from tcg.financial_ledger_entries le where le.source_key=$2) as recorded_minor,
       exists(select 1 from tcg.financial_ledger_entries le
              where le.order_item_id=oi.id and le.entry_type in ('PLATFORM_FEE','PAYMENT_FEE')
                and le.source_key<>$2) as other_fee
from tcg.order_items oi
join tcg.orders o on o.id=oi.order_id
left join tcg.order_item_reconciliations rec on rec.order_item_id=oi.id
where oi.id=$1
for update of o
"""


async def record_fee(connection: Any, *, order_item_id: UUID, fee_minor: int, source_note: str) -> dict[str, Any]:
    """Record Whatnot's fee for one sold card inside the caller's transaction. Founder check is the caller's.

    RECORDED writes; ALREADY_RECORDED (same amount again) writes nothing.
    Anything else raises HTTPException and writes nothing.
    """

    note = " ".join(str(source_note or "").split())
    if not 1 <= len(note) <= 300:
        raise HTTPException(status_code=422, detail="Say where the fee figure comes from (up to 300 characters)")
    if isinstance(fee_minor, bool) or not isinstance(fee_minor, int) or fee_minor <= 0:
        raise HTTPException(status_code=422, detail="The fee must be a whole number of pence above nothing")
    order_id = await connection.fetchval("select order_id from tcg.order_items where id=$1", order_item_id)
    if order_id is None:
        raise HTTPException(status_code=404, detail="Order item not found")
    await _lock(connection, order_id, order_item_id)
    key = fee_key(order_item_id)
    row = await connection.fetchrow(LINE_SQL, order_item_id, key)
    if row is None:
        raise HTTPException(status_code=404, detail="Order item not found")
    if row["source"] != "SHOPIFY" or row["sales_channel"] != WHATNOT:
        raise HTTPException(status_code=422, detail="This card was not sold on Whatnot")
    if row["recorded_minor"] is not None:
        if int(row["recorded_minor"]) == -fee_minor:
            return {"status": "ALREADY_RECORDED", "order_item_id": str(order_item_id), "fee_minor": fee_minor}
        raise HTTPException(status_code=409, detail="A different Whatnot fee is already recorded for this card")
    if row["fees_reconciled_at"] is not None or row["other_fee"]:
        raise HTTPException(status_code=409, detail="Fees for this card are already confirmed")
    if row["order_status"] not in OPEN_STATUSES:
        raise HTTPException(status_code=409, detail="This order was refunded or cancelled: there is nothing to release")
    if fee_minor >= int(row["net_sale_minor"]):
        raise HTTPException(status_code=422, detail="The fee must be less than the sale price")
    inserted = await connection.fetchval(
        """
        insert into tcg.financial_ledger_entries(
          owner_id,order_id,order_item_id,entry_type,amount_minor,
          currency,funds_status,source_key,occurred_at,notes
        ) values($1,$2,$3,'PLATFORM_FEE',$4,'GBP','PENDING',$5,clock_timestamp(),$6)
        on conflict(source_key) do nothing
        returning 1
        """,
        row["owner_id"], order_id, order_item_id, -fee_minor, key, f"{FEE_NOTE}: {note}")
    confirmed = await connection.fetchval(
        """
        insert into tcg.order_item_reconciliations(order_item_id,order_id,owner_id,fees_reconciled_at,fees_source)
        values($1,$2,$3,clock_timestamp(),$4)
        on conflict(order_item_id) do update
          set fees_reconciled_at=clock_timestamp(), fees_source=$4,
              updated_at=clock_timestamp(), version=tcg.order_item_reconciliations.version+1
          where tcg.order_item_reconciliations.fees_reconciled_at is null
        returning 1
        """,
        order_item_id, order_id, row["owner_id"], f"{FEE_SOURCE}:{fee_minor}")
    if not inserted or not confirmed:
        # Both are checked under the locks above; reaching here means a writer skipped them.
        raise HTTPException(status_code=409, detail="Fees for this card changed while recording: try again")
    log.info("WHATNOT_SHOPIFY_FEE_RECORDED order_item_id=%s fee_minor=%s", order_item_id, fee_minor)
    return {"status": "RECORDED", "order_item_id": str(order_item_id), "order_id": str(order_id),
            "order_number": row["order_number"], "fee_minor": fee_minor}


async def reverse_fees_after_refund(connection: Any, order_id: UUID) -> list[dict[str, Any]]:
    """Give back the recorded Whatnot fee of every fully refunded line of a Whatnot order, once.

    Called by the Shopify refund webhook inside its transaction; does nothing
    (one read) for an ordinary Shopify order.
    """

    if await connection.fetchval(f"select {SALES_CHANNEL_OF_O} from tcg.orders o where o.id=$1",
                                 order_id) != WHATNOT:
        return []
    out = []
    items = await connection.fetch("select id from tcg.order_items where order_id=$1 order by id", order_id)
    for item in items:
        order_item_id = item["id"]
        await connection.execute("select pg_advisory_xact_lock(hashtext($1))", str(order_item_id))
        row = await connection.fetchrow(
            """
            select oi.owner_id, oi.net_sale_minor,
                   (select coalesce(sum(re.amount_minor),0)::bigint from tcg.refund_events re
                     where re.order_item_id=oi.id) as refunded_minor,
                   (select -le.amount_minor from tcg.financial_ledger_entries le where le.source_key=$2) as fee_minor,
                   exists(select 1 from tcg.financial_ledger_entries le where le.source_key=$3) as reversed,
                   exists(select 1 from tcg.financial_ledger_entries le
                          where le.source_key='release:' || oi.id::text || ':available') as released
            from tcg.order_items oi where oi.id=$1
            """,
            order_item_id, fee_key(order_item_id), fee_reversal_key(order_item_id))
        if row["fee_minor"] is None or row["reversed"] or int(row["refunded_minor"]) < int(row["net_sale_minor"]):
            continue
        bucket = "AVAILABLE" if row["released"] else "PENDING"
        await connection.execute(
            """
            insert into tcg.financial_ledger_entries(
              owner_id,order_id,order_item_id,entry_type,amount_minor,
              currency,funds_status,source_key,occurred_at,available_at,notes
            ) values($1,$2,$3,'PLATFORM_FEE',$4,'GBP',$5,$6,clock_timestamp(),
                     case when $5='AVAILABLE' then clock_timestamp() else null end,$7)
            on conflict(source_key) do nothing
            """,
            row["owner_id"], order_id, order_item_id, int(row["fee_minor"]), bucket,
            fee_reversal_key(order_item_id), REVERSAL_NOTE)
        out.append({"order_item_id": str(order_item_id), "reversed_minor": int(row["fee_minor"]),
                    "funds_status": bucket})
    return out


# --------------------------------------------------------------------------- identifiers


MATCHING_ORDERS_SQL = """
select o.id, o.source_reference from tcg.orders o
where o.source='SHOPIFY' and o.sales_channel is null
  and (($1='source_name' and lower(o.origin_source_name)=lower($2))
       or ($1='app_id' and o.origin_app_id=$2))
order by o.placed_at, o.id
limit 500
"""

FEES_TOUCHED_SQL = """
select exists(
  select 1 from tcg.order_items oi
  left join tcg.order_item_reconciliations rec on rec.order_item_id=oi.id
  where oi.order_id=$1
    and (rec.fees_reconciled_at is not null
         or exists(select 1 from tcg.financial_ledger_entries le
                   where le.order_item_id=oi.id
                     and (le.entry_type in ('PLATFORM_FEE','PAYMENT_FEE')
                          or le.source_key='release:' || oi.id::text || ':available'))))
"""


async def add_identifier(connection: Any, *, field: str, value: str, note: str) -> dict[str, Any]:
    """Add one Whatnot identifier and mark earlier untouched orders from it. Founder check is the caller's."""

    if field not in FIELDS:
        raise HTTPException(status_code=422, detail="Field must be source_name or app_id")
    value = str(value or "").strip()
    probe = order_origin({field: value})[field]
    if probe is None or probe != value:
        raise HTTPException(status_code=422, detail="That is not a value Shopify could send in this field")
    if (field == "app_id" and (value == ONLINE_STORE_APP_ID or value in TEST_APP_IDS)) or (
            field == "source_name" and (value.lower() == ONLINE_STORE_SOURCE_NAME or value in TEST_APP_IDS)):
        raise HTTPException(status_code=422,
                            detail="That is the Online Store or a test app, not Whatnot: it cannot be added")
    note = " ".join(str(note or "").split())
    if not 1 <= len(note) <= 300:
        raise HTTPException(status_code=422, detail="Say which order this was read from (up to 300 characters)")
    existing = await connection.fetchrow(
        "select channel from tcg.sales_channel_identifiers where field=$1 and "
        "(case when $1='source_name' then lower(value)=lower($2) else value=$2 end)", field, value)
    if existing is not None:
        status = "ALREADY_ADDED"
    else:
        await connection.execute(
            "insert into tcg.sales_channel_identifiers(field,value,channel,note) values($1,$2,$3,$4)",
            field, value, WHATNOT, note)
        status = "ADDED"
    marked, review = [], []
    for row in await connection.fetch(MATCHING_ORDERS_SQL, field, value):
        await connection.execute("select pg_advisory_xact_lock(hashtext($1))", str(row["id"]))
        if await connection.fetchval(FEES_TOUCHED_SQL, row["id"]):
            review.append(str(row["id"]))
            continue
        updated = await connection.fetchval(
            "update tcg.orders set sales_channel=$2, updated_at=now() "
            "where id=$1 and source='SHOPIFY' and sales_channel is null returning 1", row["id"], WHATNOT)
        if updated:
            marked.append(str(row["id"]))
            # The order was held as an unknown origin; it is now a Whatnot sale, which waits for
            # Whatnot's fee instead.
            actor = await connection.fetchval("select tcg.current_user_id()")
            await resolve_channel_alert_in_transaction(
                connection, SHOPIFY_ORDER_ORIGIN_UNKNOWN, str(row["source_reference"]), actor)
    if review:
        log.warning("WHATNOT_IDENTIFIER_ORDERS_NEED_REVIEW field=%s orders=%s", field, ",".join(review))
    return {"status": status, "field": field, "value": value, "channel": WHATNOT,
            "orders_marked_whatnot": marked, "orders_need_review": review}


# --------------------------------------------------------------------------- founder routes

router = APIRouter(prefix="/api/v1/founder/whatnot-shopify", tags=["whatnot-shopify"])


class IdentifierRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    field: Literal["source_name", "app_id"]
    value: str = Field(min_length=1, max_length=200)
    note: str = Field(min_length=1, max_length=300)


class FeeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fee_minor: int = Field(gt=0, strict=True)
    source_note: str = Field(min_length=1, max_length=300)


@router.get("/identifiers")
async def list_identifiers(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        await require_business_founder(connection)
        await _require_ready(connection)
        rows = await connection.fetch(
            "select field,value,channel,note,created_at from tcg.sales_channel_identifiers order by created_at")
    return jsonable_encoder({"identifiers": [dict(r) for r in rows]})


@router.post("/identifiers")
async def post_identifier(payload: IdentifierRequest, request: Request,
                          user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        await require_business_founder(connection)
        await _require_ready(connection)
        # user_connection is one transaction: a refusal writes nothing.
        return jsonable_encoder(await add_identifier(
            connection, field=payload.field, value=payload.value, note=payload.note))


@router.get("/recent-origins")
async def recent_origins(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)],
                         limit: int = Query(50, ge=1, le=200)) -> dict:
    """Recent Shopify orders with what Shopify said about where they came from (to read off Whatnot's)."""

    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        await require_business_founder(connection)
        await _require_ready(connection)
        rows = await connection.fetch(
            """select id as order_id, order_number, placed_at, status, origin_source_name, origin_app_id,
                      coalesce(sales_channel, source) as channel
               from tcg.orders where source='SHOPIFY' order by placed_at desc, id limit $1""", limit)
    return jsonable_encoder({"orders": [dict(r) for r in rows]})


@router.post("/order-items/{order_item_id}/fee")
async def post_fee(order_item_id: UUID, payload: FeeRequest, request: Request,
                   user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        await require_business_founder(connection)
        await _require_ready(connection)
        return jsonable_encoder(await record_fee(
            connection, order_item_id=order_item_id, fee_minor=payload.fee_minor,
            source_note=payload.source_note))
