"""Postage labels attached to sold order lines (owner decision 2 Dec 2026).

Royal Mail Click & Drop is not used. For an eBay order a founder buys the
label in eBay Seller Hub (eBay Delivery: a Royal Mail label PDF, or a QR code
for Post Office drop-off) and uploads it here with its tracking number. The
seller who posts the card opens it from their sold order, prints it (or shows
the QR code at the counter) and then taps the existing "Mark as posted".

eBay's own label-purchase API is limited release, so the app cannot buy the
label itself yet. ``attach_label`` is the seam for that day: a "bought through
eBay's API" source stores its file with ``store_label_file`` and calls
``attach_label`` with its own ``source``; nothing else changes.

Privacy: the label shows the buyer's name and address. The file is stored
privately (``object_storage.put_order_label``), is never given a signed or
public link, and is only streamed back to the line's owner or a founder with
``Cache-Control: no-store``. Nothing read from the file, and no file name, is
logged, returned in an error or written to the database.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import io
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any, Mapping
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from . import order_posting
from .access_control import current_access_context, require_platform_admin
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .object_storage import (
    ORDER_LABEL_MAX_BYTES,
    ORDER_LABEL_TYPES,
    ObjectStorageError,
    configured_object_storage,
)
from .posting_rules import (
    ASSUMED_DELIVERY_DAYS,
    SERVICE_LABELS,
    SPECIAL_DELIVERY,
    TRACKED,
    may_assume_delivered,
    required_service,
)

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/fulfilment", tags=["seller-fulfilment"])
admin_router = APIRouter(prefix="/api/v1/fulfilment/admin", tags=["founder-fulfilment"])

SOURCE_EBAY_SELLER_HUB_UPLOAD = "EBAY_SELLER_HUB_UPLOAD"
# Order channel each label source may be attached to. A later
# "EBAY_API_PURCHASE" source is added here (the table already accepts it).
LABEL_SOURCE_CHANNELS = {SOURCE_EBAY_SELLER_HUB_UPLOAD: "EBAY"}

# What the founder can pick, and which posting rule each one satisfies.
SERVICES: dict[str, dict[str, str]] = {
    "ROYAL_MAIL_TRACKED_48": {"label": "Royal Mail Tracked 48", "carrier": "Royal Mail", "meets": TRACKED},
    "ROYAL_MAIL_TRACKED_24": {"label": "Royal Mail Tracked 24", "carrier": "Royal Mail", "meets": TRACKED},
    "ROYAL_MAIL_SPECIAL_DELIVERY": {"label": "Royal Mail Special Delivery", "carrier": "Royal Mail",
                                    "meets": SPECIAL_DELIVERY},
    "OTHER_TRACKED": {"label": "Other tracked service", "carrier": "", "meets": TRACKED},
}

# Base64 of the largest allowed file, plus the small JSON around it.
MAX_UPLOAD_BODY_BYTES = (ORDER_LABEL_MAX_BYTES * 4) // 3 + 8_192
UPLOAD_SECONDS = 45
MAX_LABEL_MB = ORDER_LABEL_MAX_BYTES // 1_000_000

LABEL_COLUMNS = """id,order_item_id,owner_id,uploaded_by_user_id,object_key,content_type,size_bytes,sha256,
  tracking_number,carrier,service,source,created_at"""

LABEL_LINE_SQL = """
select oi.id as order_item_id, oi.owner_id, o.source, o.status as order_status, o.source_reference,
       coalesce(oi.net_sale_minor, oi.sale_price_minor) as sale_minor,
       i.status as physical_status, eol.ebay_order_id,
       f.tracking_number as posted_tracking, f.posted_at, f.delivered_at
from tcg.order_items oi
join tcg.orders o on o.id=oi.order_id
join tcg.inventory_items i on i.id=oi.inventory_id and i.owner_id=oi.owner_id
left join tcg.ebay_order_item_links eol on eol.order_item_id=oi.id and eol.owner_id=oi.owner_id
left join tcg.order_item_fulfilments f on f.order_item_id=oi.id
where oi.id=$1
"""

_labels_table_ready = False


class LabelUpload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    file_base64: str = Field(min_length=8)
    tracking_number: str = Field(min_length=6, max_length=40)
    service: str = Field(max_length=40)
    carrier: str | None = Field(default=None, max_length=60)

    @field_validator("tracking_number", "carrier", "service")
    @classmethod
    def _strip(cls, value: str | None) -> str | None:
        value = (value or "").strip()
        return value or None

    @field_validator("tracking_number")
    @classmethod
    def _tracking(cls, value: str | None) -> str:
        if value is None or not order_posting.TRACKING_RE.fullmatch(value):
            raise ValueError("Tracking numbers are 6 to 40 letters, numbers, spaces or dashes")
        return value

    @field_validator("service")
    @classmethod
    def _service(cls, value: str | None) -> str:
        if value not in SERVICES:
            raise ValueError("Choose the postage service from the list")
        return value


# --- pure helpers -----------------------------------------------------------

def detect_label_type(data: bytes) -> str:
    """'pdf', 'png' or 'jpg', decided from the bytes themselves; ValueError otherwise.

    The browser's stated type and the file name are never trusted (or read).
    Images must decode fully, so a renamed or truncated file is refused.
    """

    if data.startswith(b"%PDF-"):
        if b"%%EOF" not in data[-2048:]:
            raise ValueError("incomplete pdf")
        return "pdf"
    expected = "PNG" if data.startswith(b"\x89PNG\r\n\x1a\n") else "JPEG" if data.startswith(b"\xff\xd8\xff") else None
    if expected is None:
        raise ValueError("unsupported type")
    from PIL import Image

    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.format != expected or image.width * image.height > 60_000_000:
                raise ValueError("unsupported image")
            image.load()
    except ValueError:
        raise
    except Exception as exc:  # noqa: BLE001 - any decode failure is the same refusal
        raise ValueError("unreadable image") from exc
    return "png" if expected == "PNG" else "jpg"


def service_warning(service: str, sale_minor: int | None) -> str | None:
    """A plain warning when the chosen service is below the posting rule for this price (never blocks)."""

    needed = required_service(sale_minor)
    if needed == SPECIAL_DELIVERY and SERVICES.get(service, {}).get("meets") != SPECIAL_DELIVERY:
        return (f"This card sold for over £75, so it should go by {SERVICE_LABELS[SPECIAL_DELIVERY]}. "
                "The label was saved; replace it if you bought the wrong service.")
    return None


def _summary(label: Mapping[str, Any]) -> dict[str, Any]:
    service = str(label["service"])
    return {
        "state": "READY",
        "text": "Label ready",
        "tracking_number": label["tracking_number"],
        "carrier": label["carrier"],
        "service": service,
        "service_label": SERVICES.get(service, {}).get("label") or service.replace("_", " ").title(),
        "content_type": label["content_type"],
        "attached_at": label["created_at"],
    }


def label_view(row: Mapping[str, Any], label: Mapping[str, Any] | None, *, labels_ready: bool,
               founder: bool, base: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Label fields for one sold line on the seller and founder screens.

    Shopify lines get ``label: None`` and nothing else changes for them. An
    eBay line is "Label ready" or "Label on its way"; the seller can only mark
    it posted once the label is there (tracked postage always).
    """

    channel = "EBAY" if str(row.get("source") or "").upper() == "EBAY" else "SHOPIFY"
    if channel != "EBAY":
        return {"channel": channel, "label": None}
    base = base or {}
    paid = str(row.get("order_status") or "").upper() == "PAID"
    delivered = row.get("delivered_at") is not None
    view: dict[str, Any] = {"channel": channel}
    if label is not None:
        summary = _summary(label)
        summary["service_warning"] = service_warning(summary["service"], row.get("net_sale_minor")) if founder else None
        # Once the buyer has the card the seller no longer needs their address.
        summary["can_print"] = founder or not delivered
        view["label"] = summary
    else:
        view["label"] = {"state": "WAITING", "text": "Label on its way", "can_print": False}
    if founder:
        view["can_add_label"] = labels_ready and paid and not delivered
        view["can_remove_label"] = labels_ready and label is not None
    else:
        view["can_mark_posted"] = bool(base.get("can_mark_posted")) and label is not None
    return view


# --- database ---------------------------------------------------------------

async def labels_ready(connection: Any) -> bool:
    """False until the label table's migration is applied, so older screens keep working."""

    global _labels_table_ready
    if not _labels_table_ready:
        _labels_table_ready = bool(await connection.fetchval(
            "select to_regclass('tcg.order_item_labels') is not null"))
    return _labels_table_ready


async def current_labels(connection: Any, order_item_ids: list[Any]) -> tuple[bool, dict[Any, dict[str, Any]]]:
    """(table_ready, current label per order item). Row-level security limits sellers to their own."""

    if not await labels_ready(connection):
        return False, {}
    if not order_item_ids:
        return True, {}
    rows = await connection.fetch(
        f"""select {LABEL_COLUMNS} from tcg.order_item_labels
            where order_item_id = any($1::uuid[]) and replaced_at is null and removed_at is null""",
        order_item_ids)
    return True, {row["order_item_id"]: dict(row) for row in rows}


async def labels_for_rows(connection: Any, rows: list[Any]) -> tuple[bool, dict[Any, dict[str, Any]]]:
    """Current labels for the eBay lines on a page of sold cards.

    A page with no eBay line runs no query at all, so Shopify-only lists are
    read exactly as before.
    """

    ids = [row["order_item_id"] for row in rows if str(row.get("source") or "").upper() == "EBAY"]
    return await current_labels(connection, ids) if ids else (False, {})


async def posting_label(connection: Any, order_item_id: UUID, typed_tracking: str | None, *,
                        founder: bool) -> dict[str, Any] | None:
    """Tracking for an eBay line that is being marked posted (called by ``order_posting.record_posted``).

    The label's number is the one that counts. A seller cannot mark an eBay
    card posted before its label is attached; a founder can (typing the number).
    """

    _ready, labels = await current_labels(connection, [order_item_id])
    label = labels.get(order_item_id)
    if label is None:
        if not founder:
            raise HTTPException(409, "The label for this card is on its way. You can mark it as posted once it is here.")
        return None
    if typed_tracking is not None and typed_tracking != label["tracking_number"]:
        raise HTTPException(409, "The label already has a tracking number. Leave the tracking number blank.")
    return {"tracking_number": label["tracking_number"], "carrier": label["carrier"], "tracking_source": "FOUNDER"}


def _check_label_line(row: Any, channel: str, tracking_number: str) -> None:
    if row is None:
        raise HTTPException(404, "Sold card not found")
    if row["source"] != channel:
        raise HTTPException(409, "A label can only be added here for a card sold on eBay.")
    if row["order_status"] != "PAID":
        raise HTTPException(409, "This order is cancelled, refunded or under review, so it should not be posted.")
    if row["physical_status"] != "SOLD":
        raise HTTPException(409, "This card is not recorded as sold.")
    if not row["ebay_order_id"] or str(row["ebay_order_id"]) != str(row["source_reference"]):
        raise HTTPException(409, "This sale is not linked to its eBay order yet. Drop Rate will check it.")
    if row["delivered_at"] is not None:
        raise HTTPException(409, "This card is already delivered, so it does not need a label.")
    if row["posted_tracking"] and row["posted_tracking"] != tracking_number:
        raise HTTPException(409, "This card is already posted with a different tracking number.")


async def attach_label(connection: Any, *, order_item_id: UUID, stored: Mapping[str, Any], content_type: str,
                       tracking_number: str, carrier: str, service: str, source: str,
                       actor_user_id: UUID) -> dict[str, Any]:
    """Make ``stored`` the one current label for an order line; earlier labels are kept as history.

    The seam every label source uses. The caller's connection must be a
    platform admin's (the database refuses anyone else) and ``stored`` must
    come from ``store_label_file``. Returns ``{"state", "label", "sale_minor",
    "posted"}`` where state is ATTACHED, REPLACED or UNCHANGED (same file and
    details sent again).
    """

    channel = LABEL_SOURCE_CHANNELS.get(source)
    if channel is None:
        raise ValueError("Unknown label source")
    await connection.execute("select pg_advisory_xact_lock(hashtext($1))", f"order-label:{order_item_id}")
    line = await connection.fetchrow(LABEL_LINE_SQL, order_item_id)
    _check_label_line(line, channel, tracking_number)
    current = await connection.fetchrow(
        f"""select {LABEL_COLUMNS} from tcg.order_item_labels
            where order_item_id=$1 and replaced_at is null and removed_at is null for update""",
        order_item_id)
    result = {"sale_minor": line["sale_minor"], "posted": line["posted_at"] is not None,
              "needs_tracking": line["posted_at"] is not None and not line["posted_tracking"]}
    if current is not None and (current["sha256"], current["tracking_number"], current["carrier"],
                                current["service"], current["source"]) == (
            stored["sha256"], tracking_number, carrier, service, source):
        return {**result, "state": "UNCHANGED", "label": dict(current)}
    if current is not None:
        await connection.execute(
            "update tcg.order_item_labels set replaced_at=clock_timestamp() where id=$1", current["id"])
    created = await connection.fetchrow(
        f"""insert into tcg.order_item_labels(order_item_id,owner_id,uploaded_by_user_id,object_key,content_type,
              size_bytes,sha256,tracking_number,carrier,service,source)
            values($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)
            returning {LABEL_COLUMNS}""",
        order_item_id, line["owner_id"], actor_user_id, stored["key"], content_type, stored["size_bytes"],
        stored["sha256"], tracking_number, carrier, service, source)
    return {**result, "state": "REPLACED" if current is not None else "ATTACHED", "label": dict(created)}


async def store_label_file(data: bytes) -> tuple[dict[str, Any], str]:
    """Check the file by content and store it privately. Returns (stored object, content type)."""

    if not data or len(data) > ORDER_LABEL_MAX_BYTES:
        raise HTTPException(413, f"Choose a label file up to {MAX_LABEL_MB} MB.")
    try:
        extension = await asyncio.to_thread(detect_label_type, data)
    except ValueError:
        raise HTTPException(422, "Choose the label as a PDF, PNG or JPEG file.") from None
    storage = configured_object_storage()
    if storage is None:
        raise HTTPException(503, "Label storage is not switched on. Nothing was saved.")
    try:
        stored = await asyncio.to_thread(storage.put_order_label, data, extension=extension)
    except ObjectStorageError:
        log.error("ORDER_LABEL_STORE_FAILED")
        raise HTTPException(503, "The label could not be saved. Try again.") from None
    return dict(stored), ORDER_LABEL_TYPES[extension]


async def _read_upload(request: Request) -> LabelUpload:
    declared = request.headers.get("content-length")
    too_large = HTTPException(413, f"Choose a label file up to {MAX_LABEL_MB} MB.")
    if declared is not None and (not declared.isdigit() or int(declared) > MAX_UPLOAD_BODY_BYTES):
        raise too_large
    body = bytearray()
    try:
        async with asyncio.timeout(UPLOAD_SECONDS):
            async for chunk in request.stream():
                if len(body) + len(chunk) > MAX_UPLOAD_BODY_BYTES:
                    raise too_large
                body.extend(chunk)
    except TimeoutError:
        raise HTTPException(408, "The upload timed out. Try again.") from None
    try:
        return LabelUpload.model_validate(json.loads(bytes(body)))
    except ValidationError as exc:
        # Field messages only: never echo the submitted values.
        fields = {str(error["loc"][0]) for error in exc.errors() if error.get("loc")}
        if "tracking_number" in fields:
            detail = "Tracking numbers are 6 to 40 letters, numbers, spaces or dashes."
        elif "service" in fields:
            detail = "Choose the postage service from the list."
        else:
            detail = "Choose the label file, its tracking number and the postage service."
        raise HTTPException(422, detail) from None
    except ValueError:
        raise HTTPException(422, "Choose the label file, its tracking number and the postage service.") from None


# --- routes -----------------------------------------------------------------

@admin_router.put("/{order_item_id}/label")
async def founder_upload_label(order_item_id: UUID, request: Request,
                               user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """A founder attaches (or replaces) the label bought in eBay Seller Hub."""

    pool, request_id = request.app.state.db_pool, request.state.request_id
    async with user_connection(pool, user.user_id, request_id) as connection:
        await require_platform_admin(connection)
        if not await labels_ready(connection):
            raise HTTPException(503, "Labels are not switched on yet. Nothing was saved.")
    payload = await _read_upload(request)
    service = SERVICES[payload.service]
    carrier = payload.carrier or service["carrier"]
    if not carrier:
        raise HTTPException(422, "Enter the carrier for this label.")
    try:
        data = base64.b64decode(payload.file_base64, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(422, "Choose the label as a PDF, PNG or JPEG file.") from None
    # Refuse a wrong line before anything is stored.
    async with user_connection(pool, user.user_id, request_id) as connection:
        await require_platform_admin(connection)
        _check_label_line(await connection.fetchrow(LABEL_LINE_SQL, order_item_id),
                          LABEL_SOURCE_CHANNELS[SOURCE_EBAY_SELLER_HUB_UPLOAD], payload.tracking_number)
    stored, content_type = await store_label_file(data)
    async with user_connection(pool, user.user_id, request_id) as connection:
        await require_platform_admin(connection)
        result = await attach_label(
            connection, order_item_id=order_item_id, stored=stored, content_type=content_type,
            tracking_number=payload.tracking_number, carrier=carrier, service=payload.service,
            source=SOURCE_EBAY_SELLER_HUB_UPLOAD, actor_user_id=user.user_id)
    tracking_state = None
    if result["needs_tracking"]:
        # Already posted without a number: add it once through the posting record's own path.
        posted = await order_posting.record_posted(
            pool, user.user_id, request_id, order_item_id,
            order_posting.PostedRequest(tracking_number=payload.tracking_number, carrier=carrier),
            owner_id=None, founder=True)
        tracking_state = posted["state"]
    log.info("ORDER_LABEL_%s order_item_id=%s", result["state"], order_item_id)
    summary = _summary(result["label"])
    summary["service_warning"] = service_warning(payload.service, result["sale_minor"])
    return jsonable_encoder({"state": result["state"], "label": summary, "tracking_state": tracking_state,
                             "service_warning": summary["service_warning"]})


@admin_router.delete("/{order_item_id}/label")
async def founder_remove_label(order_item_id: UUID, request: Request,
                               user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """A founder takes the current label off an order line (the record is kept, marked removed)."""

    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        await require_platform_admin(connection)
        if not await labels_ready(connection):
            raise HTTPException(503, "Labels are not switched on yet. Nothing was changed.")
        removed = await connection.fetchval(
            """update tcg.order_item_labels set removed_at=clock_timestamp(), removed_by_user_id=$2
               where order_item_id=$1 and replaced_at is null and removed_at is null returning id""",
            order_item_id, user.user_id)
    if removed is None:
        raise HTTPException(404, "This card has no label to remove.")
    log.info("ORDER_LABEL_REMOVED order_item_id=%s", order_item_id)
    return {"state": "REMOVED"}


# Its own path (8 Dec 2026): GET /to-ship/{id}/label is the Shopify-label status route
# (shipping_labels.py, registered first), which shadowed this one, so an uploaded eBay label
# could never be opened.
@router.get("/to-ship/{order_item_id}/uploaded-label")
async def open_label(order_item_id: UUID, request: Request,
                     user: Annotated[AuthenticatedUser, Depends(require_user)]) -> Response:
    """Stream the label to the seller who owns this sold line, or to a founder. Never cached."""

    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        access = await current_access_context(connection)
        founder = access["access_role"] == "PLATFORM_ADMIN"
        label = None
        if await labels_ready(connection):
            label = await connection.fetchrow(
                """select l.object_key,l.content_type,l.size_bytes,l.sha256,f.delivered_at
                   from tcg.order_item_labels l
                   left join tcg.order_item_fulfilments f on f.order_item_id=l.order_item_id
                   where l.order_item_id=$1 and l.replaced_at is null and l.removed_at is null
                     and ($2::uuid is null or l.owner_id=$2)""",
                order_item_id, None if founder else access["owner_id"])
    if label is None:
        raise HTTPException(404, "There is no label for this card yet.")
    if label["delivered_at"] is not None and not founder:
        raise HTTPException(409, "This card has been delivered, so its label is no longer shown.")
    storage = configured_object_storage()
    if storage is None:
        raise HTTPException(503, "The label cannot be opened right now. Try again.")
    try:
        data = await asyncio.to_thread(storage.read_order_label, label["object_key"],
                                       expected_sha256=label["sha256"], expected_size=label["size_bytes"])
    except ObjectStorageError:
        log.error("ORDER_LABEL_READ_FAILED order_item_id=%s", order_item_id)
        raise HTTPException(503, "The label cannot be opened right now. Try again.") from None
    extension = label["object_key"].rsplit(".", 1)[-1]
    return Response(content=data, media_type=label["content_type"], headers={
        "Cache-Control": "no-store, private",
        "Pragma": "no-cache",
        "Content-Disposition": f'inline; filename="postage-label.{extension}"',
        "X-Content-Type-Options": "nosniff",
    })


# --- delivery for eBay lines ------------------------------------------------

EBAY_AWAITING_DELIVERY_SQL = """
select f.order_item_id, f.posted_at, f.carrier_status
from tcg.order_item_fulfilments f
join tcg.order_items oi on oi.id=f.order_item_id
join tcg.orders o on o.id=oi.order_id and o.source in ('EBAY','WHATNOT') and o.status in ('PAID','PARTIALLY_REFUNDED')
where f.delivered_at is null
order by f.posted_at limit $1
"""


async def refresh_ebay_deliveries(pool: Any, actor_user_id: UUID, request_id: str, *,
                                  limit: int = 50, now: datetime | None = None) -> dict[str, int]:
    """Assume delivery for posted eBay cards 5 days after posting (same owner rule as Shopify).

    Posted Whatnot cards follow the same rule: Drop Rate reads no carrier feed for them either.

    The app has no carrier feed for eBay labels, so there is no carrier
    "delivered" (or carrier problem) to read; a founder can still mark
    delivery by hand earlier. No eBay call is made. Runs as a platform admin.
    """

    async with user_connection(pool, actor_user_id, request_id) as connection:
        await require_platform_admin(connection)
        pending = await connection.fetch(EBAY_AWAITING_DELIVERY_SQL, limit)
    now = now or datetime.now(timezone.utc)
    counts = {"checked": len(pending), "assumed": 0}
    for item in pending:
        if not may_assume_delivered(item["posted_at"], now, item["carrier_status"]):
            continue
        async with user_connection(pool, actor_user_id, request_id) as connection:
            await require_platform_admin(connection)
            if await order_posting.record_delivered(
                    connection, item["order_item_id"], item["posted_at"] + timedelta(days=ASSUMED_DELIVERY_DAYS),
                    "ASSUMED", f"No carrier delivery update within {ASSUMED_DELIVERY_DAYS} days of posting",
                    actor_user_id):
                counts["assumed"] += 1
    return counts
