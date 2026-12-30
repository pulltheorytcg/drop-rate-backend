"""Posted and delivered records for sold cards (plan 16 WP-C1/C2).

Owner decision 29 Nov 2026 (option b): Drop Rate buys the postage label in
Shopify admin and sends it to the seller, who posts the card. Buying the label
in Shopify fulfils the order line, stores the tracking number and emails the
buyer, so this module never writes to Shopify. It records:

* the seller's (or founder's) confirmation that the card is posted, with the
  tracking number if they have it, falling back to the tracking Shopify holds
  for that exact order line;
* the delivered date, from Shopify's own fulfilment record (``deliveredAt``)
  or set by the founder with a reason. Delivery starts the 7-day wait before a
  seller's money becomes available (owner decision 9), so only Drop Rate may
  record it: the endpoint is admin-only and the database refuses it from
  anyone else (``tcg.guard_order_item_fulfilment``).

No buyer name or address is read or stored here.
"""
from __future__ import annotations

import logging
import re
from datetime import date, datetime, time, timedelta, timezone
from typing import Annotated, Any
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .access_control import current_access_context, require_platform_admin
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .posting_rules import (
    ASSUMED_DELIVERY_DAYS, CARRIER_PROBLEM_STATUSES, SERVICE_LABELS, UNTRACKED, may_assume_delivered,
)
from .shopify_pipeline import flag_order_for_founder
from .settings import get_settings
from .shopify_client import ShopifyAdminClient, ShopifyApiError
from .shopify_shipping_labels import canonical_shopify_line_gid, canonical_shopify_order_gid
from .untracked_postage import untracked_order_items, untracked_postage_enabled

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/fulfilment", tags=["seller-fulfilment"])
admin_router = APIRouter(prefix="/api/v1/fulfilment/admin", tags=["founder-fulfilment"])

TRACKING_RE = re.compile(r"^[A-Za-z0-9 -]{6,40}$")
EVENT_STATUS_RE = re.compile(r"^[A-Z_]{2,40}$")
CANCELLED_DISPLAY = {"CANCELED", "LABEL_VOIDED", "FAILURE"}

ORDER_FULFILMENTS_QUERY = """
query DropRateOrderLineFulfilments($id: ID!) {
  order(id: $id) {
    id
    fulfillments(first: 25) {
      id
      createdAt
      deliveredAt
      estimatedDeliveryAt
      displayStatus
      trackingInfo(first: 3) { company number url }
      events(first: 50) { nodes { id status happenedAt } }
      fulfillmentLineItems(first: 50) { nodes { lineItem { id } } }
    }
  }
}
"""

SOLD_LINE_SQL = """
select oi.id as order_item_id, oi.owner_id, o.source, o.status as order_status,
       o.source_reference, o.placed_at, i.status as physical_status,
       coalesce(i.source_record->'quick_sell'->>'who_posts','SELF') as who_posts,
       sol.shopify_order_id, sol.shopify_line_item_id, eol.ebay_order_id,
       f.order_item_id is not null as already_posted
from tcg.order_items oi
join tcg.orders o on o.id=oi.order_id
join tcg.inventory_items i on i.id=oi.inventory_id and i.owner_id=oi.owner_id
left join tcg.shopify_order_item_links sol on sol.order_item_id=oi.id and sol.owner_id=oi.owner_id
left join tcg.ebay_order_item_links eol on eol.order_item_id=oi.id and eol.owner_id=oi.owner_id
left join tcg.order_item_fulfilments f on f.order_item_id=oi.id
where oi.id=$1 and ($2::uuid is null or oi.owner_id=$2)
"""

FULFILMENT_COLUMNS = """order_item_id,owner_id,who_posted,carrier,tracking_number,tracking_url,
  tracking_source,shopify_fulfillment_gid,posted_at,delivered_at,delivered_source,version"""


class PostedRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    posted_on: date | None = None
    tracking_number: str | None = Field(default=None, max_length=40)
    carrier: str | None = Field(default=None, max_length=60)

    @field_validator("tracking_number", "carrier")
    @classmethod
    def _strip(cls, value: str | None) -> str | None:
        value = (value or "").strip()
        return value or None

    @field_validator("tracking_number")
    @classmethod
    def _tracking(cls, value: str | None) -> str | None:
        if value is not None and not TRACKING_RE.fullmatch(value):
            raise ValueError("Tracking numbers are 6 to 40 letters, numbers, spaces or dashes")
        return value


class DeliveredRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    delivered_on: date
    reason: str = Field(min_length=3, max_length=500)


def line_fulfilment(order: Any, line_gid: str) -> dict[str, Any] | None:
    """The latest live Shopify fulfilment containing ``line_gid``, or None.

    Pure: takes the ``order`` object from ORDER_FULFILMENTS_QUERY. Cancelled,
    failed or voided fulfilments are ignored. Tracking values that do not look
    like a tracking number are dropped rather than stored.
    """

    if not isinstance(order, dict):
        return None
    matches = []
    for fulfilment in order.get("fulfillments") or []:
        if not isinstance(fulfilment, dict) or fulfilment.get("displayStatus") in CANCELLED_DISPLAY:
            continue
        nodes = ((fulfilment.get("fulfillmentLineItems") or {}).get("nodes")) or []
        if any(isinstance(n, dict) and (n.get("lineItem") or {}).get("id") == line_gid for n in nodes):
            matches.append(fulfilment)
    if not matches:
        return None
    latest = max(matches, key=lambda f: str(f.get("createdAt") or ""))
    tracking = next((t for t in latest.get("trackingInfo") or [] if isinstance(t, dict)), {})
    number = str(tracking.get("number") or "").strip()
    url = str(tracking.get("url") or "").strip()
    fulfilment_id = str(latest.get("id") or "")
    return {
        "shopify_fulfillment_gid": fulfilment_id if fulfilment_id.startswith("gid://shopify/Fulfillment/") else None,
        "tracking_number": number if TRACKING_RE.fullmatch(number) else None,
        "tracking_url": url if url.startswith("https://") else None,
        "carrier": (str(tracking.get("company") or "").strip() or None),
        "delivered_at": _parse_time(latest.get("deliveredAt")),
        "display_status": latest.get("displayStatus"),
        "created_at": _parse_time(latest.get("createdAt")),
        "estimated_delivery_at": _parse_time(latest.get("estimatedDeliveryAt")),
        # Status + time only: event street/town/postcode are never read or stored.
        "events": [
            {"gid": str(e.get("id")), "status": str(e.get("status")), "happened_at": _parse_time(e.get("happenedAt"))}
            for e in ((latest.get("events") or {}).get("nodes") or [])
            if isinstance(e, dict) and str(e.get("id") or "").startswith("gid://shopify/FulfillmentEvent/")
            and EVENT_STATUS_RE.fullmatch(str(e.get("status") or "")) and _parse_time(e.get("happenedAt"))
        ],
    }


def _parse_time(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _client() -> ShopifyAdminClient | None:
    settings = get_settings()
    if not all((settings.shopify_shop_domain, settings.shopify_client_id,
                settings.shopify_client_secret, settings.shopify_api_version)):
        return None
    return ShopifyAdminClient(shop_domain=settings.shopify_shop_domain, client_id=settings.shopify_client_id,
                              client_secret=settings.shopify_client_secret,
                              api_version=settings.shopify_api_version)


async def read_line_fulfilment(order_reference: str, line_reference: str,
                               client: ShopifyAdminClient | None = None) -> tuple[bool, dict[str, Any] | None]:
    """(read_ok, fulfilment) for one order line; never raises.

    ``read_ok`` is False when Shopify could not be asked (not configured,
    bad reference, API error), so callers never treat an outage as "no update".
    """

    try:
        order_gid = canonical_shopify_order_gid(order_reference)
        line_gid = canonical_shopify_line_gid(line_reference)
        client = client or _client()
        if client is None:
            return False, None
        data = await client.graphql(query=ORDER_FULFILMENTS_QUERY, variables={"id": order_gid})
        if not isinstance(data.get("order"), dict):
            return False, None
        return True, line_fulfilment(data.get("order"), line_gid)
    except (ValueError, ShopifyApiError) as exc:
        log.warning("SHOPIFY_LINE_FULFILMENT_UNAVAILABLE type=%s", type(exc).__name__)
        return False, None


async def shopify_line_fulfilment(order_reference: str, line_reference: str,
                                  client: ShopifyAdminClient | None = None) -> dict[str, Any] | None:
    """Best-effort read of Shopify's fulfilment for one order line; never raises."""

    return (await read_line_fulfilment(order_reference, line_reference, client))[1]


async def _mark_untracked_sent(pool: Any, user_id: UUID, request_id: str, order_item_id: UUID,
                               order_reference: str | None, line_reference: str | None,
                               client: ShopifyAdminClient | None) -> str:
    """Mark an untracked line sent in Shopify and keep its fulfilment id. Returns the state; never raises."""

    from .untracked_dispatch import mark_sent
    try:
        outcome = await mark_sent(client or _client(), order_reference, line_reference)
    except Exception as exc:  # noqa: BLE001 - the posting record stands whatever happens here
        log.warning("UNTRACKED_DISPATCH_FAILED type=%s", type(exc).__name__)
        return "UNAVAILABLE"
    log.info("UNTRACKED_DISPATCH state=%s order_item_id=%s", outcome["state"], order_item_id)
    if outcome["shopify_fulfillment_gid"]:
        try:
            async with user_connection(pool, user_id, request_id) as connection:
                await connection.execute(
                    """update tcg.order_item_fulfilments set shopify_fulfillment_gid=$2,version=version+1,updated_at=now()
                       where order_item_id=$1 and shopify_fulfillment_gid is null""",
                    order_item_id, outcome["shopify_fulfillment_gid"])
        except Exception as exc:  # noqa: BLE001 - the buyer was told; the id is only a convenience
            log.warning("UNTRACKED_DISPATCH_ID_NOT_KEPT type=%s", type(exc).__name__)
    return outcome["state"]


def _posted_at(posted_on: date | None, placed_at: datetime) -> datetime:
    now = datetime.now(timezone.utc)
    if posted_on is None or posted_on == now.date():
        return now
    if posted_on > now.date():
        raise HTTPException(422, "The posted date cannot be in the future.")
    posted = datetime.combine(posted_on, time(12, 0), tzinfo=timezone.utc)
    if posted_on < placed_at.astimezone(timezone.utc).date():
        raise HTTPException(422, "The posted date cannot be before the card sold.")
    return max(posted, placed_at)


def _check_sold_line(row: Any) -> None:
    if row is None:
        raise HTTPException(404, "Sold card not found")
    if row["source"] == "EBAY":
        # eBay sales (order_labels.py): same checks, against the eBay order link.
        if row["order_status"] != "PAID":
            raise HTTPException(409, "This order is cancelled, refunded or under review, so it should not be posted.")
        if row["physical_status"] != "SOLD":
            raise HTTPException(409, "This card is not recorded as sold.")
        if not row["ebay_order_id"] or str(row["ebay_order_id"]) != str(row["source_reference"]):
            raise HTTPException(409, "This sale is not linked to its eBay order yet. Drop Rate will check it.")
        return
    if row["source"] == "WHATNOT":
        # Whatnot sales: same checks; the Whatnot order link is checked by
        # _check_whatnot_link (a separate read, only for Whatnot lines).
        if row["order_status"] != "PAID":
            raise HTTPException(409, "This order is cancelled, refunded or under review, so it should not be posted.")
        if row["physical_status"] != "SOLD":
            raise HTTPException(409, "This card is not recorded as sold.")
        return
    if row["source"] != "SHOPIFY" or row["order_status"] != "PAID":
        raise HTTPException(409, "This order is cancelled, refunded or under review, so it should not be posted.")
    if row["physical_status"] != "SOLD":
        raise HTTPException(409, "This card is not recorded as sold.")
    if not row["shopify_order_id"] or not row["shopify_line_item_id"] \
            or str(row["shopify_order_id"]) != str(row["source_reference"]):
        raise HTTPException(409, "This sale is not linked to its Shopify order yet. Drop Rate will check it.")


async def _check_whatnot_link(connection: Any, row: Any) -> None:
    """A Whatnot line must be linked to exactly the Whatnot order it was recorded from."""

    linked = await connection.fetchval(
        "select whatnot_order_id from tcg.whatnot_order_item_links where order_item_id=$1 and owner_id=$2",
        row["order_item_id"], row["owner_id"])
    if not linked or str(linked) != str(row["source_reference"]):
        raise HTTPException(409, "This sale is not linked to its Whatnot order yet. Drop Rate will check it.")


async def record_posted(pool: Any, user_id: UUID, request_id: str, order_item_id: UUID,
                        payload: PostedRequest, *, owner_id: UUID | None, founder: bool,
                        client: ShopifyAdminClient | None = None) -> dict[str, Any]:
    """Record that a sold card was posted. Idempotent; tracking may be added once later."""

    async with user_connection(pool, user_id, request_id) as connection:
        row = await connection.fetchrow(SOLD_LINE_SQL, order_item_id, owner_id)
        _check_sold_line(row)
        who_posted = "DROP_RATE" if row["who_posts"] == "DROP_RATE" else "SELF"
        if who_posted == "DROP_RATE" and not founder:
            raise HTTPException(409, "Drop Rate posts this card for you, so there is nothing to do here.")
        posted_at = _posted_at(payload.posted_on, row["placed_at"])
        order_reference, line_reference = row["shopify_order_id"], row["shopify_line_item_id"]
        # "ebay" here means "not a Shopify order": no Shopify fulfilment is read.
        ebay, remote = row["source"] in {"EBAY", "WHATNOT"}, None
        if row["source"] == "WHATNOT":
            # Tracking for a Whatnot sale is typed in; nothing is sent to Whatnot.
            await _check_whatnot_link(connection, row)
        elif ebay:
            # The uploaded eBay label carries the tracking number; no Shopify read.
            from .order_labels import posting_label
            remote = await posting_label(connection, order_item_id, payload.tracking_number, founder=founder)
            if remote is not None:
                payload = payload.model_copy(update={"tracking_number": None})

    # Read Shopify outside any database transaction.
    if payload.tracking_number is None and not ebay:
        remote = await shopify_line_fulfilment(order_reference, line_reference, client)
    tracking = payload.tracking_number or (remote or {}).get("tracking_number")
    source = None if tracking is None else ((remote or {}).get("tracking_source", "SHOPIFY")
                                            if payload.tracking_number is None
                                            else "FOUNDER" if founder else "SELLER")
    carrier = payload.carrier or ((remote or {}).get("carrier") if payload.tracking_number is None else None)
    url = (remote or {}).get("tracking_url") if payload.tracking_number is None else None
    fulfilment_gid = (remote or {}).get("shopify_fulfillment_gid")
    if untracked_postage_enabled() and row["source"] == "SHOPIFY" and tracking is None \
            and not row["already_posted"]:
        # No number, and the buyer verifiably chose the untracked option (owner decision 30 Dec 2026):
        # record the service so the order reads as untracked. Any other order is recorded as before.
        if order_item_id in await untracked_order_items(pool, request_id, [order_item_id]):
            carrier = SERVICE_LABELS[UNTRACKED]

    async with user_connection(pool, user_id, request_id) as connection:
        created = await connection.fetchrow(
            f"""insert into tcg.order_item_fulfilments(order_item_id,owner_id,who_posted,carrier,tracking_number,
                  tracking_url,tracking_source,shopify_fulfillment_gid,posted_at,created_by_user_id)
                values($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)
                on conflict (order_item_id) do nothing
                returning {FULFILMENT_COLUMNS}""",
            order_item_id, row["owner_id"], who_posted, carrier, tracking, url, source, fulfilment_gid,
            posted_at, user_id)
        if created is not None:
            outcome = {"state": "POSTED", "fulfilment": dict(created)}
        else:
            existing = await connection.fetchrow(
                f"select {FULFILMENT_COLUMNS} from tcg.order_item_fulfilments where order_item_id=$1 for update",
                order_item_id)
            if existing is None:  # pragma: no cover - conflict row hidden by RLS
                raise HTTPException(404, "Sold card not found")
            if tracking and existing["tracking_number"] is None:
                updated = await connection.fetchrow(
                    f"""update tcg.order_item_fulfilments set tracking_number=$2,tracking_source=$3,
                          carrier=coalesce(carrier,$4),tracking_url=coalesce(tracking_url,$5),
                          shopify_fulfillment_gid=coalesce(shopify_fulfillment_gid,$6),
                          version=version+1,updated_at=now()
                        where order_item_id=$1 and tracking_number is null
                        returning {FULFILMENT_COLUMNS}""",
                    order_item_id, tracking, source, carrier, url, fulfilment_gid)
                return {"state": "TRACKING_ADDED", "fulfilment": dict(updated or existing)}
            if tracking and existing["tracking_number"] and tracking != existing["tracking_number"] \
                    and payload.tracking_number is not None:
                raise HTTPException(409, "This card already has a different tracking number. Contact Drop Rate to change it.")
            outcome = {"state": "ALREADY_POSTED", "fulfilment": dict(existing)}
    # The buyer chose untracked post: tell Shopify outside the transaction, so the buyer gets the dispatch
    # email. A retry tries again until Shopify holds it; a line already marked sent is left alone.
    record = outcome["fulfilment"]
    if untracked_postage_enabled() and row["source"] == "SHOPIFY" \
            and record.get("carrier") == SERVICE_LABELS[UNTRACKED] and not record.get("shopify_fulfillment_gid"):
        outcome["shopify_dispatch"] = await _mark_untracked_sent(
            pool, user_id, request_id, order_item_id, order_reference, line_reference, client)
    return outcome


async def record_delivered(connection: asyncpg.Connection, order_item_id: UUID, delivered_at: datetime,
                           source: str, reason: str, user_id: UUID) -> dict[str, Any] | None:
    """Set delivery once on a posted card. The caller's connection must be a platform admin's."""

    row = await connection.fetchrow(
        f"""update tcg.order_item_fulfilments set delivered_at=greatest($2,posted_at),delivered_source=$3,
              delivered_reason=$4,delivered_by_user_id=$5,version=version+1,updated_at=now()
            where order_item_id=$1 and delivered_at is null
            returning {FULFILMENT_COLUMNS}""",
        order_item_id, delivered_at, source, reason, user_id)
    return dict(row) if row else None


@router.post("/to-ship/{order_item_id}/posted")
async def seller_posted(order_item_id: UUID, payload: PostedRequest, request: Request,
                        user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """The seller confirms they posted their own sold card."""

    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        access = await current_access_context(connection)
    result = await record_posted(request.app.state.db_pool, user.user_id, request.state.request_id,
                                 order_item_id, payload, owner_id=access["owner_id"], founder=False)
    return jsonable_encoder(result)


@admin_router.post("/{order_item_id}/posted")
async def founder_posted(order_item_id: UUID, payload: PostedRequest, request: Request,
                         user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """The founder records posting for any sold card (Drop Rate-posted, or on a seller's behalf)."""

    result = await record_posted(request.app.state.db_pool, user.user_id, request.state.request_id,
                                 order_item_id, payload, owner_id=None, founder=True)
    return jsonable_encoder(result)


@admin_router.post("/{order_item_id}/delivered")
async def founder_delivered(order_item_id: UUID, payload: DeliveredRequest, request: Request,
                            user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """The founder records delivery by hand, with a reason (audited)."""

    if payload.delivered_on > datetime.now(timezone.utc).date():
        raise HTTPException(422, "The delivered date cannot be in the future.")
    delivered_at = datetime.combine(payload.delivered_on, time(12, 0), tzinfo=timezone.utc)
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        await require_platform_admin(connection)
        row = await record_delivered(connection, order_item_id, delivered_at, "FOUNDER",
                                     payload.reason.strip(), user.user_id)
        if row is None:
            exists = await connection.fetchval(
                "select delivered_at is not null from tcg.order_item_fulfilments where order_item_id=$1",
                order_item_id)
            if exists is None:
                raise HTTPException(409, "Record the card as posted before marking it delivered.")
            raise HTTPException(409, "Delivery is already recorded for this card.")
    return jsonable_encoder({"state": "DELIVERED", "fulfilment": row})


async def record_tracking(pool: Any, actor_user_id: UUID, request_id: str, item: Any,
                          remote: dict[str, Any]) -> int:
    """Store new carrier events and the latest status; alert the founder on a carrier problem.

    Returns 1 when anything new was recorded. Idempotent: events are unique by
    Shopify id, and the status row only changes when the status changes.
    """

    status = remote.get("display_status")
    if not (isinstance(status, str) and EVENT_STATUS_RE.fullmatch(status)):
        status = None
    events = remote.get("events") or []
    latest_at = max((e["happened_at"] for e in events), default=None)
    changed = 0
    async with user_connection(pool, actor_user_id, request_id) as connection:
        await require_platform_admin(connection)
        for event in events:
            inserted = await connection.fetchval(
                """insert into tcg.order_item_tracking_events(order_item_id,owner_id,shopify_event_gid,status,happened_at)
                   values($1,$2,$3,$4,$5) on conflict (shopify_event_gid) do nothing returning 1""",
                item["order_item_id"], item["owner_id"], event["gid"], event["status"], event["happened_at"])
            changed |= bool(inserted)
        if status and status != item.get("carrier_status"):
            await connection.execute(
                """update tcg.order_item_fulfilments
                   set carrier_status=$2,carrier_status_at=coalesce($3,now()),
                       estimated_delivery_at=coalesce($4,estimated_delivery_at),
                       version=version+1,updated_at=now()
                   where order_item_id=$1""",
                item["order_item_id"], status, latest_at, remote.get("estimated_delivery_at"))
            changed = 1
            if status in CARRIER_PROBLEM_STATUSES:
                await flag_order_for_founder(
                    connection,
                    code="DELIVERY_PROBLEM",
                    order_reference=str(item["shopify_order_id"]),
                    dedupe_suffix=f"{item['order_item_id']}:{status}",
                    title=f"Delivery problem: {status.replace('_', ' ').lower()}",
                    detail="The carrier reported a problem delivering this card. Its money is not released "
                           "and no payout is made until it is delivered.",
                    recommended_action="Check the tracking and contact the buyer or seller if needed.",
                    metadata={"order_item_id": str(item["order_item_id"]), "carrier_status": status},
                )
    return int(bool(changed))


async def refresh_carrier_deliveries(pool: Any, actor_user_id: UUID, request_id: str, *, limit: int = 50,
                                     client: ShopifyAdminClient | None = None) -> dict[str, int]:
    """Read Shopify for posted, undelivered cards and record carrier-confirmed delivery.

    Reads only; one Shopify call per order; database writes happen after each
    read, never during it. ``actor_user_id`` must be a platform admin.
    """

    async with user_connection(pool, actor_user_id, request_id) as connection:
        await require_platform_admin(connection)
        pending = await connection.fetch(
            """select f.order_item_id,f.owner_id,f.posted_at,f.carrier_status,
                      sol.shopify_order_id,sol.shopify_line_item_id
               from tcg.order_item_fulfilments f
               join tcg.shopify_order_item_links sol on sol.order_item_id=f.order_item_id
               where f.delivered_at is null
               order by f.posted_at limit $1""", limit)
    client = client or _client()
    counts = {"checked": 0, "delivered": 0, "assumed": 0, "unavailable": 0, "status_updates": 0}
    if client is None:
        counts["unavailable"] = len(pending)
        return counts
    now = datetime.now(timezone.utc)
    for item in pending:
        counts["checked"] += 1
        read_ok, remote = await read_line_fulfilment(
            item["shopify_order_id"], item["shopify_line_item_id"], client)
        if not read_ok:
            counts["unavailable"] += 1
            continue
        status = (remote or {}).get("display_status")
        if remote is not None:
            counts["status_updates"] += await record_tracking(pool, actor_user_id, request_id, item, remote)
        if status == "DELIVERED" and (remote or {}).get("delivered_at") is not None:
            delivered_at, source, reason, key = remote["delivered_at"], "CARRIER", "", "delivered"
        elif may_assume_delivered(item["posted_at"], now, status):
            # Owner decision 29 Nov 2026: no carrier delivery update -> treat
            # as delivered 5 days after posting (never on a carrier problem).
            delivered_at = item["posted_at"] + timedelta(days=ASSUMED_DELIVERY_DAYS)
            source, key = "ASSUMED", "assumed"
            reason = f"No carrier delivery update within {ASSUMED_DELIVERY_DAYS} days of posting"
        else:
            continue
        async with user_connection(pool, actor_user_id, request_id) as connection:
            await require_platform_admin(connection)
            if await record_delivered(connection, item["order_item_id"], delivered_at, source, reason,
                                      actor_user_id):
                counts[key] += 1
    return counts


@admin_router.post("/refresh-deliveries")
async def founder_refresh_deliveries(request: Request,
                                     user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Check Shopify now for delivered cards (the founder can run this any time)."""

    counts = await refresh_carrier_deliveries(request.app.state.db_pool, user.user_id, request.state.request_id)
    # eBay cards have no carrier feed: the 5-day rule only (order_labels.py).
    from .ebay_posting_detect import detect_posted_from_ebay
    try:
        found = await detect_posted_from_ebay(request.app.state.db_pool, user.user_id, request.state.request_id)
        counts["ebay_posted"] = found["posted"]
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - the delivery check below must still run
        log.error("EBAY_POSTING_DETECT_FAILED type=%s", type(exc).__name__)
    from .order_labels import refresh_ebay_deliveries
    ebay = await refresh_ebay_deliveries(request.app.state.db_pool, user.user_id, request.state.request_id)
    counts["checked"] += ebay["checked"]
    counts["assumed"] += ebay["assumed"]
    return counts


AWAITING_POSTING_SQL = """
select oi.id as order_item_id, oi.owner_id, o.placed_at,
       sol.shopify_order_id, sol.shopify_line_item_id,
       coalesce(i.source_record->'quick_sell'->>'who_posts','SELF') as who_posts
from tcg.order_items oi
join tcg.orders o on o.id=oi.order_id and o.source='SHOPIFY' and o.status='PAID'
join tcg.inventory_items i on i.id=oi.inventory_id and i.owner_id=oi.owner_id and i.status='SOLD'
join tcg.shopify_order_item_links sol
  on sol.order_item_id=oi.id and sol.owner_id=oi.owner_id and sol.shopify_order_id=o.source_reference
left join tcg.order_item_fulfilments f on f.order_item_id=oi.id
where f.order_item_id is null and o.placed_at > now() - interval '60 days'
order by o.placed_at, oi.id
limit $1
"""

# The same waiting line, asked about on its own (a seller has just opened it).
AWAITING_ONE_SQL = AWAITING_POSTING_SQL.replace("\norder by o.placed_at", "\n  and oi.id=$2\norder by o.placed_at")
assert AWAITING_ONE_SQL != AWAITING_POSTING_SQL


async def detect_posted_from_shopify(pool: Any, actor_user_id: UUID, request_id: str, *, limit: int = 50,
                                     client: ShopifyAdminClient | None = None,
                                     only_item: UUID | None = None) -> dict[str, int]:
    """Record "posted" automatically once Shopify has a label / fulfilment for the line.

    Owner decision 29 Nov 2026: when a label is produced, the tracking is
    applied with no one typing it. Buying a Shopify Shipping label (or any
    fulfilment) for the exact order line is the signal. Reads only; one row
    per order item (``on conflict do nothing``), written as the system admin.
    """

    async with user_connection(pool, actor_user_id, request_id) as connection:
        await require_platform_admin(connection)
        waiting = (await connection.fetch(AWAITING_ONE_SQL, 1, only_item) if only_item is not None
                   else await connection.fetch(AWAITING_POSTING_SQL, limit))
    counts = {"waiting": len(waiting), "posted": 0, "unavailable": 0}
    client = client or _client()
    if client is None:
        counts["unavailable"] = len(waiting)
        return counts
    now = datetime.now(timezone.utc)
    for item in waiting:
        read_ok, remote = await read_line_fulfilment(
            item["shopify_order_id"], item["shopify_line_item_id"], client)
        if not read_ok:
            counts["unavailable"] += 1
            continue
        if remote is None:
            continue
        posted_at = remote.get("created_at") or now
        posted_at = min(max(posted_at, item["placed_at"]), now)
        async with user_connection(pool, actor_user_id, request_id) as connection:
            await require_platform_admin(connection)
            row = await connection.fetchrow(
                """insert into tcg.order_item_fulfilments(order_item_id,owner_id,who_posted,carrier,tracking_number,
                     tracking_url,tracking_source,shopify_fulfillment_gid,posted_at,created_by_user_id)
                   values($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)
                   on conflict (order_item_id) do nothing
                   returning order_item_id""",
                item["order_item_id"], item["owner_id"],
                "DROP_RATE" if item["who_posts"] == "DROP_RATE" else "SELF",
                remote.get("carrier"), remote.get("tracking_number"), remote.get("tracking_url"),
                "SHOPIFY" if remote.get("tracking_number") else None,
                remote.get("shopify_fulfillment_gid"), posted_at, actor_user_id,
            )
        if row is not None:
            counts["posted"] += 1
    return counts


DELIVERY_REFRESH_SECONDS = 900
DELIVERY_REFRESH_FIRST_DELAY_SECONDS = 300


async def run_delivery_refresh_loop(pool: Any, actor_user_id: str) -> None:
    """Every 15 minutes: pick up new labels (posted + tracking), then carrier delivery (reads only).

    Runs as the configured system admin. Any failure is logged and retried
    next hour; it never stops the other background jobs.
    """

    import asyncio
    from uuid import uuid4

    await asyncio.sleep(DELIVERY_REFRESH_FIRST_DELAY_SECONDS)
    while True:
        try:
            detected = await detect_posted_from_shopify(pool, UUID(str(actor_user_id)), f"posting-detect:{uuid4()}")
            if detected["posted"]:
                log.info("POSTING_DETECTED waiting=%s posted=%s unavailable=%s",
                         detected["waiting"], detected["posted"], detected["unavailable"])
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - background loop must keep running
            log.error("POSTING_DETECT_FAILED type=%s", type(exc).__name__)
        try:
            # In-app labels (default OFF): finish purchases nobody is watching. Reads only.
            from .shipping_labels import labels_enabled, resolve_open_labels
            if labels_enabled():
                await resolve_open_labels(pool, UUID(str(actor_user_id)), f"label-resolve:{uuid4()}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - background loop must keep running
            log.error("LABEL_RESOLVE_FAILED type=%s", type(exc).__name__)
        try:
            counts = await refresh_carrier_deliveries(pool, UUID(str(actor_user_id)), f"delivery-refresh:{uuid4()}")
            if counts["checked"]:
                log.info("DELIVERY_REFRESH checked=%s status_updates=%s delivered=%s assumed=%s unavailable=%s",
                         counts["checked"], counts["status_updates"], counts["delivered"], counts["assumed"],
                         counts["unavailable"])
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - background loop must keep running
            log.error("DELIVERY_REFRESH_FAILED type=%s", type(exc).__name__)
        try:
            # eBay's own shipping record marks a sold eBay card as posted (default OFF). Reads only.
            from .ebay_posting_detect import detect_posted_from_ebay
            found = await detect_posted_from_ebay(pool, UUID(str(actor_user_id)), f"ebay-posting-detect:{uuid4()}")
            if found["posted"] or found["unavailable"]:
                log.info("EBAY_POSTING_DETECTED waiting=%s posted=%s unavailable=%s",
                         found["waiting"], found["posted"], found["unavailable"])
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - background loop must keep running
            log.error("EBAY_POSTING_DETECT_FAILED type=%s", type(exc).__name__)
        try:
            from .order_labels import refresh_ebay_deliveries
            ebay = await refresh_ebay_deliveries(pool, UUID(str(actor_user_id)), f"ebay-delivery:{uuid4()}")
            if ebay["assumed"]:
                log.info("EBAY_DELIVERY_REFRESH checked=%s assumed=%s", ebay["checked"], ebay["assumed"])
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - background loop must keep running
            log.error("EBAY_DELIVERY_REFRESH_FAILED type=%s", type(exc).__name__)
        await asyncio.sleep(DELIVERY_REFRESH_SECONDS)
