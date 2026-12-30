"""In-app postage labels through Shopify Shipping (owner decision 2 Dec 2026).

A seller (or a founder) who posts a sold card taps **Get label**. The app buys
the right Royal Mail label for that parcel through Shopify Shipping and then
offers **Print label**. Printing again never buys again.

Switched OFF by default (``TCG_SHOPIFY_LABELS_ENABLED``). While off, every
route here refuses and nothing else in the app changes.

How a double purchase is made impossible
----------------------------------------
Every attempt is one row in ``tcg.shipping_label_purchases``. The row is
committed as RESERVED *before* Shopify is asked, and the database allows one
live row per Shopify fulfilment order and per parcel. So a second tap, a
retry, or a second server finds the first row and waits on it. If Shopify
does not answer clearly the row becomes UNKNOWN and stays live: it is only
ever resolved by reading Shopify (or by the founder after checking Shopify
admin), never by buying again.

What Shopify's API does not offer (schema checked 2 Dec 2026)
-------------------------------------------------------------
* No list of rates or prices before purchase, and no price on the bought
  label (``ShippingLabel`` has no cost field; ``ShippingLabelPurchaseResult``
  has none either). So no price limit can be enforced before buying. The
  per-service amount here is an **estimate** (``*_ESTIMATE_MINOR``): it is
  counted against the daily spend cap until the real charge is recorded, and
  a recorded charge above it raises a founder alert. The **hard** limits are
  the daily label count and the daily spend cap, both checked under a lock
  before anything is bought. The real charge is typed in by the founder from
  the Shopify bill (``record_label_cost``) because no API field returns it.
  Shopify itself refuses (``RATES_NOT_FOUND``) when the exact carrier and
  service asked for is not offered; nothing else is ever bought instead.
* No mutation to void a label. The founder voids in Shopify admin, then
  records it here; the app reverses the cost only when Shopify shows the
  label itself voided (fulfilment ``displayStatus`` ``LABEL_VOIDED``). A
  cancelled fulfilment whose label was not voided is still a paid label.
* "Not bought" on an unclear purchase reads Shopify first (the purchase
  result, then the order's fulfilments) and adopts a label Shopify has.

Tracking and "posted" are not written here: buying a label creates Shopify's
fulfilment, which ``order_posting.detect_posted_from_shopify`` already reads.

No buyer name or address is read, stored, logged or returned by this module.
The only place buyer details appear is the label document itself, which is
streamed to the person entitled to print it and never stored.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any, Literal, Mapping
from urllib.parse import urlsplit
from uuid import UUID

import asyncpg
import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .access_control import current_access_context, require_platform_admin
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .posting_rules import SERVICE_LABELS, SPECIAL_DELIVERY, TRACKED, required_service
from .settings import get_settings
from .shopify_client import ShopifyAdminClient, ShopifyApiError
from .shopify_shipping_labels import (
    ConfirmedShipment,
    LabelPurchaseRefused,
    build_confirmed_label_input,
    canonical_shopify_line_gid,
    canonical_shopify_order_gid,
    ensure_label_api_version,
    poll_shopify_label_result,
    purchase_confirmed_shopify_label,
    read_fulfilment_label_gid,
    read_shopify_label,
)
from .untracked_postage import untracked_order_items, untracked_postage_enabled

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/fulfilment", tags=["seller-fulfilment"])
admin_router = APIRouter(prefix="/api/v1/fulfilment/admin/labels", tags=["founder-fulfilment"])

LIVE_STATUSES = ("RESERVED", "SUBMITTED", "PURCHASED", "UNKNOWN")
POLL_ATTEMPTS = 4
POLL_INTERVAL_SECONDS = 1.5
# A reserved row whose request never came back (server stopped mid-call).
RESERVED_STALE_AFTER = timedelta(minutes=2)
# Shopify says most purchases finish in seconds; after this it is "unclear".
SUBMITTED_UNKNOWN_AFTER = timedelta(minutes=10)
SHIP_IN = timedelta(hours=2)
MAX_DOCUMENT_BYTES = 10 * 1024 * 1024
DOCUMENT_TYPES = {"PDF": "application/pdf", "PNG": "image/png", "ZPL": "text/plain"}
# Shopify's FulfillmentDisplayStatus for a label that was voided. Only this
# counts as a void: a fulfilment can be cancelled while its label stays live.
LABEL_VOIDED = "LABEL_VOIDED"
CANCELLED_FULFILMENT = {"CANCELED", "CANCELLED", "FAILURE", LABEL_VOIDED}
# Shopify's package type for the label (CustomPackage ``type``). The shipping
# profile (tcg.shopify_shipping_profiles) stores weight and size but has no
# package-type column, so every labelled parcel is sent as a large-letter
# style ENVELOPE (a card mailer or a slab in a padded envelope). The owner
# confirms this on the first real label (runbook step 4).
PACKAGE_TYPE = "ENVELOPE"


# ---------------------------------------------------------------------------
# Settings (all environment variables; every default keeps labels off or safe)
# ---------------------------------------------------------------------------
_CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def _flag(name: str) -> bool:
    return os.getenv(name, "false").strip().lower() == "true"


def _number(name: str, default: int, *, minimum: int, maximum: int) -> int:
    """A bounded whole number. Anything unreadable becomes 0, which refuses."""

    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        return 0
    return value if minimum <= value <= maximum else 0


def _code(name: str) -> str:
    value = os.getenv(name, "").strip()
    return value if _CODE_RE.fullmatch(value) else ""


def labels_enabled() -> bool:
    """Master switch. Default OFF: nothing is bought and the screens do not change."""

    return _flag("TCG_SHOPIFY_LABELS_ENABLED")


@dataclass(frozen=True, slots=True)
class LabelSettings:
    split_enabled: bool
    carrier_code: str
    carrier_name: str
    service_codes: Mapping[str, str]
    # An ESTIMATE per service, not a limit Shopify enforces (no price before purchase).
    cost_estimates_minor: Mapping[str, int]
    daily_max_labels: int
    daily_max_spend_minor: int
    max_raw_cards_per_parcel: int
    document_hosts: tuple[str, ...]
    # Buy the service the buyer chose at checkout when no Shopify codes are set (see service_selection).
    buyer_service_enabled: bool = False


def label_settings() -> LabelSettings:
    return LabelSettings(
        split_enabled=_flag("TCG_SHOPIFY_LABEL_SPLIT_ENABLED"),
        # Shopify's own codes for this shop. There is no API to list them, so
        # they stay empty (= refuse) until the owner confirms the real values.
        carrier_code=_code("TCG_SHOPIFY_LABEL_CARRIER_CODE"),
        carrier_name=os.getenv("TCG_SHOPIFY_LABEL_CARRIER_NAME", "Royal Mail").strip() or "Royal Mail",
        service_codes={
            TRACKED: _code("TCG_SHOPIFY_LABEL_TRACKED_SERVICE_CODE"),
            SPECIAL_DELIVERY: _code("TCG_SHOPIFY_LABEL_SPECIAL_DELIVERY_SERVICE_CODE"),
        },
        # Counted against the daily spend cap until the real charge is recorded;
        # a recorded charge above it alerts the founder. It cannot stop a dearer
        # purchase: Shopify gives no price before buying.
        cost_estimates_minor={
            TRACKED: _number("TCG_SHOPIFY_LABEL_TRACKED_ESTIMATE_MINOR", 500, minimum=1, maximum=5_000),
            SPECIAL_DELIVERY: _number("TCG_SHOPIFY_LABEL_SPECIAL_DELIVERY_ESTIMATE_MINOR", 1_200,
                                      minimum=1, maximum=10_000),
        },
        daily_max_labels=_number("TCG_SHOPIFY_LABEL_DAILY_MAX_LABELS", 10, minimum=0, maximum=500),
        daily_max_spend_minor=_number("TCG_SHOPIFY_LABEL_DAILY_MAX_SPEND_MINOR", 5_000,
                                      minimum=0, maximum=500_000),
        max_raw_cards_per_parcel=_number("TCG_SHOPIFY_LABEL_MAX_RAW_CARDS_PER_PARCEL", 4,
                                         minimum=1, maximum=10),
        document_hosts=tuple(
            host.strip().casefold().lstrip(".")
            for host in os.getenv("TCG_SHOPIFY_LABEL_DOCUMENT_HOSTS", "").split(",") if host.strip()
        ),
        buyer_service_enabled=_flag("TCG_SHOPIFY_LABEL_BUYER_SERVICE_ENABLED"),
    )


# ---------------------------------------------------------------------------
# Plain reasons. Each has what happened and what to do next.
# ---------------------------------------------------------------------------
MANUAL_NEXT = "Drop Rate will send you the label. Post the card, then tap Mark as posted."
REASONS: dict[str, tuple[str, str]] = {
    "LABELS_OFF": ("Labels in the app are switched off.", MANUAL_NEXT),
    "LABELS_NOT_INSTALLED": ("Labels in the app are not set up yet.", MANUAL_NEXT),
    "LABEL_HOSTS_NOT_SET": ("This label can only be printed from Shopify admin until Drop Rate finishes "
                            "setting up printing in the app.", "Drop Rate will send you the label."),
    "EBAY_ORDER": ("This card sold on eBay. Labels in the app only work for Shopify orders.", MANUAL_NEXT),
    "ORDER_NOT_PAID": ("This order was refunded, cancelled or is under review, so it should not be posted.",
                       "Do not post it. Contact Drop Rate if you think this is wrong."),
    "CARD_NOT_SOLD": ("This card is not recorded as sold.", "Contact Drop Rate."),
    "ORDER_NOT_LINKED": ("This sale is not linked to its Shopify order yet.", "Drop Rate will check it."),
    "ALREADY_POSTED": ("This card is already recorded as posted.", "Nothing more to do."),
    "UNTRACKED_POSTAGE": ("The buyer chose untracked postage, so there is no label for this order.",
                          "Use a Royal Mail 2nd Class Large Letter stamp, post the card, then tap Mark as posted. "
                          "There is no tracking number to enter."),
    "DROP_RATE_POSTS": ("Drop Rate posts this card for you.", "Nothing to do here."),
    "ADDRESS_MISSING": ("We need the address you post from. It goes on the label as the return address.",
                        "Add your posting address, then tap Get label."),
    "PACKAGING_MISSING": ("The packaging size and weight for this card are not set up.", MANUAL_NEXT),
    "PARCEL_NEEDS_WEIGHING": ("This parcel needs weighing before a label can be bought.", MANUAL_NEXT),
    "NOT_A_CARD": ("Labels in the app are for single cards only.", MANUAL_NEXT),
    "SERVICE_NOT_SET_UP": ("The Royal Mail service this card needs is not set up for labels in the app.",
                           MANUAL_NEXT),
    "SERVICE_NOT_OFFERED": ("Shopify does not offer the Royal Mail service this card needs for this parcel.",
                            MANUAL_NEXT),
    "DAILY_LABEL_LIMIT": ("Today's limit on labels bought in the app has been reached.",
                          "Try again tomorrow, or Drop Rate will send you the label."),
    "DAILY_SPEND_LIMIT": ("Today's limit on postage spend in the app has been reached.",
                          "Try again tomorrow, or Drop Rate will send you the label."),
    "SHOPIFY_UNAVAILABLE": ("Shopify could not be reached. Nothing was bought.", "Try again in a few minutes."),
    "SHOPIFY_NOT_CONNECTED": ("Shopify is not connected for labels.", MANUAL_NEXT),
    "ORDER_CHANGED_IN_SHOPIFY": ("Shopify shows this order as cancelled, unpaid or already sent.",
                                 "Do not post it until Drop Rate has checked."),
    "NOT_UK": ("This order is going outside the UK, which needs customs forms.", MANUAL_NEXT),
    "SHARED_PARCEL": ("This order has cards from more than one sender, and Shopify has them as one parcel.",
                      MANUAL_NEXT),
    "SHOPIFY_REFUSED": ("Shopify refused to make the label. Nothing was bought.",
                        "Tap Try again. If it fails again, post it the usual way and tell Drop Rate."),
    "SHOPIFY_LABELS_NOT_READY": ("Label buying is not switched on in the Shopify store yet. Nothing was bought.",
                                 "Drop Rate has been told. Post this one the usual way, then tap Mark as posted."),
    "PURCHASE_FAILED": ("The label could not be bought. Nothing was charged.",
                        "Tap Try again. If it fails again, Drop Rate will send you the label."),
    "UNCLEAR": ("We could not confirm whether the label was bought. Drop Rate has been told and is checking.",
                "Do not buy postage yourself. Check back here shortly."),
    "LABEL_NOT_READY": ("The label is not ready to print yet.", "Try again in a moment."),
    "LABEL_UNAVAILABLE": ("The label could not be fetched from Shopify.",
                          "Try again in a moment. If it keeps failing, Drop Rate will send you the label."),
    "NO_SHOPIFY_LABEL": ("Shopify has no postage label for this order.",
                         "If you bought one somewhere else, print it from there."),
    "PRINT_FROM_SHOPIFY": ("This label was bought, but it can only be printed from Shopify admin.",
                           "Drop Rate will send you the label."),
}


class LabelRefused(Exception):
    """A label cannot be bought here; the manual route still works."""

    def __init__(self, code: str, status_code: int = 409) -> None:
        super().__init__(code)
        self.code, self.status_code = code, status_code


def reason(code: str) -> dict[str, str]:
    message, next_step = REASONS.get(code, REASONS["PURCHASE_FAILED"])
    return {"code": code, "message": message, "next_step": next_step}


def _refuse(code: str, status_code: int = 409) -> HTTPException:
    return HTTPException(status_code, reason(code))


# ---------------------------------------------------------------------------
# Posting address (personal data: owner-only, never logged)
# ---------------------------------------------------------------------------
_POSTCODE_RE = re.compile(r"^([A-Z]{1,2}[0-9][0-9A-Z]?)\s*([0-9][A-Z]{2})$")
_TEXT_RE = re.compile(r"^[^\x00-\x1f<>]*$")


class PostingAddress(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    first_name: str = Field(min_length=1, max_length=60)
    last_name: str = Field(min_length=1, max_length=60)
    address1: str = Field(min_length=1, max_length=120)
    address2: str = Field(default="", max_length=120)
    city: str = Field(min_length=1, max_length=80)
    postcode: str = Field(min_length=5, max_length=10)
    country_code: Literal["GB"] = "GB"

    @field_validator("first_name", "last_name", "address1", "address2", "city")
    @classmethod
    def _plain(cls, value: str) -> str:
        if not _TEXT_RE.fullmatch(value):
            raise ValueError("Use plain text only")
        return value

    @field_validator("postcode")
    @classmethod
    def _postcode(cls, value: str) -> str:
        match = _POSTCODE_RE.fullmatch(value.upper())
        if not match:
            raise ValueError("Enter a full UK postcode, for example SW1A 1AA")
        return f"{match.group(1)} {match.group(2)}"


ADDRESS_COLUMNS = "first_name,last_name,address1,address2,city,postcode,country_code,version"


def origin_address(row: Mapping[str, Any] | None) -> dict[str, str] | None:
    """Shopify's MailingAddressInput for a saved address, or None if incomplete."""

    if row is None:
        return None
    origin = {
        "firstName": str(row["first_name"] or "").strip(),
        "lastName": str(row["last_name"] or "").strip(),
        "address1": str(row["address1"] or "").strip(),
        "address2": str(row["address2"] or "").strip(),
        "city": str(row["city"] or "").strip(),
        "zip": str(row["postcode"] or "").strip(),
        "countryCode": str(row["country_code"] or "").strip(),
    }
    required = ("firstName", "lastName", "address1", "city", "zip")
    if any(not origin[key] for key in required) or origin["countryCode"] != "GB":
        return None
    return origin


@router.get("/posting-address")
async def get_posting_address(request: Request,
                              user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """The signed-in owner's own posting address (never anyone else's).

    Behind the master switch, and a clean refusal (not a 500) before the
    migration exists.
    """

    if not labels_enabled():
        raise _refuse("LABELS_OFF")
    try:
        async with user_connection(request.app.state.db_pool, user.user_id,
                                   request.state.request_id) as connection:
            access = await current_access_context(connection)
            row = await connection.fetchrow(
                f"select {ADDRESS_COLUMNS} from tcg.owner_posting_addresses where owner_id=$1", access["owner_id"])
    except asyncpg.UndefinedTableError as exc:
        raise _refuse("LABELS_NOT_INSTALLED", 503) from exc
    return {"address": dict(row) if row else None}


@router.put("/posting-address")
async def save_posting_address(payload: PostingAddress, request: Request,
                               user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Save the signed-in owner's own posting address (switch on and migration applied only)."""

    if not labels_enabled():
        raise _refuse("LABELS_OFF")
    try:
        async with user_connection(request.app.state.db_pool, user.user_id,
                                   request.state.request_id) as connection:
            access = await current_access_context(connection)
            row = await _save_address(connection, access, payload, user.user_id)
    except asyncpg.UndefinedTableError as exc:
        raise _refuse("LABELS_NOT_INSTALLED", 503) from exc
    return {"address": dict(row)}


async def _save_address(connection: asyncpg.Connection, access: Mapping[str, Any], payload: PostingAddress,
                        user_id: UUID) -> Any:
    return await connection.fetchrow(
        f"""insert into tcg.owner_posting_addresses(
              owner_id,first_name,last_name,address1,address2,city,postcode,country_code,updated_by_user_id)
            values($1,$2,$3,$4,$5,$6,$7,'GB',$8)
            on conflict (owner_id) do update set
              first_name=excluded.first_name,last_name=excluded.last_name,address1=excluded.address1,
              address2=excluded.address2,city=excluded.city,postcode=excluded.postcode,
              updated_by_user_id=excluded.updated_by_user_id,
              version=tcg.owner_posting_addresses.version+1,updated_at=now()
            returning {ADDRESS_COLUMNS}""",
        access["owner_id"], payload.first_name, payload.last_name, payload.address1, payload.address2,
        payload.city, payload.postcode, user_id)


# ---------------------------------------------------------------------------
# Pure rules
# ---------------------------------------------------------------------------
def parcel_service(net_sale_minors: list[int | None]) -> str:
    """Special Delivery when any card in the parcel sold for more than £75."""

    return required_service(max((int(v or 0) for v in net_sale_minors), default=0))


def service_selection(service: str, settings: LabelSettings) -> dict[str, Any]:
    """Shopify's carrier and service code for a posting rule; refuses if not set up."""

    code = settings.service_codes.get(service) or ""
    estimate = int(settings.cost_estimates_minor.get(service) or 0)
    if settings.carrier_code and code and estimate > 0:
        return {"service": service, "carrier_code": settings.carrier_code, "service_code": code,
                "cost_estimate_minor": estimate}
    if settings.buyer_service_enabled and not settings.carrier_code and not code and estimate > 0:
        # Shopify publishes no list of its carrier and service codes. Without a preferred rate it
        # buys the delivery method the buyer chose at checkout, so the app names no code and
        # instead checks (buyer_method_matches) that the buyer's method is the required service.
        return {"service": service, "carrier_code": BUYER_CHOICE, "service_code": BUYER_CHOICE,
                "cost_estimate_minor": estimate, "buyer_choice": True}
    raise LabelRefused("SERVICE_NOT_SET_UP")


BUYER_CHOICE = "BUYER_CHOICE"   # stored on the attempt in place of a Shopify code
_BUYER_METHOD_WORDS = {TRACKED: ("royal mail", "tracked"), SPECIAL_DELIVERY: ("royal mail", "special delivery")}
BUYER_METHOD_QUERY = """
query DropRateLabelBuyerMethod($id: ID!) {
  node(id: $id) { ... on FulfillmentOrder { id deliveryMethod { methodType presentedName } } }
}
"""


def buyer_method_matches(service: str, fulfilment_order: Any, fulfilment_order_gid: str) -> bool:
    """True only when the buyer's checkout delivery method is plainly the required Royal Mail service."""

    if not isinstance(fulfilment_order, dict) or fulfilment_order.get("id") != fulfilment_order_gid:
        return False
    method = fulfilment_order.get("deliveryMethod")
    if not isinstance(method, dict) or method.get("methodType") != "SHIPPING":
        return False
    name = " ".join(str(method.get("presentedName") or "").lower().split())
    if untracked_postage_enabled() and "untracked" in name:
        return False  # "untracked" contains "tracked": never buy a tracked label on it
    words = _BUYER_METHOD_WORDS.get(service)
    if not words or not all(word in name for word in words):
        return False
    # A name that mentions both services is not clear enough to buy on.
    return not (service == TRACKED and "special delivery" in name)


def _is_graded(item: Mapping[str, Any]) -> bool:
    return bool(str(item.get("grading_company") or "").strip() and str(item.get("grade") or "").strip())


def parcel_package(items: list[Mapping[str, Any]], profiles: Mapping[str, Mapping[str, Any]],
                   settings: LabelSettings) -> dict[str, float]:
    """Weight and size from the shipping profile; refuses anything it cannot be sure of.

    One graded slab, or up to ``max_raw_cards_per_parcel`` raw cards, fit the
    profile's packaging. Anything else needs weighing, so it goes by hand.
    """

    if not items or any(str(item.get("product_type") or "") != "CARD" for item in items):
        raise LabelRefused("NOT_A_CARD")
    graded = [_is_graded(item) for item in items]
    if any(graded) and len(items) != 1:
        raise LabelRefused("PARCEL_NEEDS_WEIGHING")
    if not any(graded) and len(items) > settings.max_raw_cards_per_parcel:
        raise LabelRefused("PARCEL_NEEDS_WEIGHING")
    profile = profiles.get("GRADED_CARD" if graded[0] else "RAW_CARD")
    if profile is None or not profile.get("active") or profile.get("weight_unit") != "GRAMS":
        raise LabelRefused("PACKAGING_MISSING")
    try:
        packed = float(profile["weight_value"])
        empty = float(profile["empty_package_weight_grams"])
        length, width, height = (float(profile[f"package_{side}_mm"]) / 10
                                 for side in ("length", "width", "height"))
    except (KeyError, TypeError, ValueError) as exc:
        raise LabelRefused("PACKAGING_MISSING") from exc
    if not (0 < empty < packed) or min(length, width, height) <= 0:
        raise LabelRefused("PACKAGING_MISSING")
    return {
        # One packed card = packaging + card; each extra raw card adds its own weight.
        "total_weight_grams": round(empty + (packed - empty) * len(items), 3),
        "empty_weight_grams": empty,
        "length_cm": length, "width_cm": width, "height_cm": height,
    }


LABEL_ORDER_QUERY = """
query DropRateLabelParcel($orderId: ID!) {
  order(id: $orderId) {
    id cancelledAt fullyPaid displayFinancialStatus displayFulfillmentStatus
    fulfillmentOrders(first: 40) {
      nodes {
        id status requestStatus orderId
        supportedActions { action }
        assignedLocation { location { id } }
        destination { countryCode }
        lineItems(first: 100) {
          nodes { id remainingQuantity requiresShipping lineItem { id } }
          pageInfo { hasNextPage }
        }
      }
      pageInfo { hasNextPage }
    }
  }
}
"""

SPLIT_MUTATION = """
mutation DropRateLabelParcelSplit($splits: [FulfillmentOrderSplitInput!]!) {
  fulfillmentOrderSplit(fulfillmentOrderSplits: $splits) {
    fulfillmentOrderSplits { fulfillmentOrder { id } remainingFulfillmentOrder { id } }
    userErrors { field code message }
  }
}
"""

LABEL_FULFILMENTS_QUERY = """
query DropRateLabelFulfilments($id: ID!) {
  order(id: $id) {
    id
    fulfillments(first: 25) {
      id createdAt status displayStatus
      shippingLabel { id }
      trackingInfo(first: 3) { company number url }
      fulfillmentLineItems(first: 50) { nodes { lineItem { id } } }
    }
  }
}
"""


def plan_parcel(order: Any, order_gid: str, own_counts: Mapping[str, int]) -> dict[str, Any]:
    """Find the one Shopify fulfilment order that is exactly this sender's parcel.

    Returns ``READY`` with its id, ``SPLIT`` with the lines to move into their
    own fulfilment order first, or raises LabelRefused. A fulfilment order is
    per location, not per sender, so a label is only ever bought for one whose
    remaining lines are exactly this sender's cards: never one that also
    holds another sender's card.
    """

    if not isinstance(order, dict) or order.get("id") != order_gid or not own_counts:
        raise LabelRefused("ORDER_NOT_LINKED")
    if (order.get("cancelledAt") or order.get("displayFinancialStatus") != "PAID"
            or order.get("fullyPaid") is not True or order.get("displayFulfillmentStatus") == "FULFILLED"):
        raise LabelRefused("ORDER_CHANGED_IN_SHOPIFY")
    fulfilment_orders = order.get("fulfillmentOrders") or {}
    if (fulfilment_orders.get("pageInfo") or {}).get("hasNextPage"):
        raise LabelRefused("SHARED_PARCEL")
    exact: list[dict[str, Any]] = []
    containing: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    for fulfilment_order in fulfilment_orders.get("nodes") or []:
        if not isinstance(fulfilment_order, dict) or fulfilment_order.get("orderId") != order_gid:
            continue
        if fulfilment_order.get("status") != "OPEN" or fulfilment_order.get("requestStatus") != "UNSUBMITTED":
            continue
        lines = fulfilment_order.get("lineItems") or {}
        nodes = [node for node in lines.get("nodes") or [] if isinstance(node, dict)]
        remaining: Counter[str] = Counter()
        valid = not (lines.get("pageInfo") or {}).get("hasNextPage")
        for node in nodes:
            quantity = node.get("remainingQuantity")
            line_gid = (node.get("lineItem") or {}).get("id")
            if (not isinstance(quantity, int) or isinstance(quantity, bool) or quantity < 0
                    or not isinstance(line_gid, str) or node.get("requiresShipping") is not True):
                valid = False
            elif quantity:
                remaining[line_gid] += quantity
        if not any((node.get("lineItem") or {}).get("id") in own_counts for node in nodes):
            continue
        if not valid:
            raise LabelRefused("SHARED_PARCEL")
        if dict(remaining) == dict(own_counts):
            exact.append(fulfilment_order)
        elif all(remaining.get(gid, 0) >= quantity for gid, quantity in own_counts.items()):
            containing.append((fulfilment_order, nodes))
    if len(exact) == 1 and not containing:
        chosen = exact[0]
        if (chosen.get("destination") or {}).get("countryCode") != "GB":
            raise LabelRefused("NOT_UK")
        if not ((chosen.get("assignedLocation") or {}).get("location") or {}).get("id"):
            raise LabelRefused("SHARED_PARCEL")
        return {"action": "READY", "fulfillment_order_gid": chosen["id"]}
    if not exact and len(containing) == 1:
        chosen, nodes = containing[0]
        actions = {(a or {}).get("action") for a in chosen.get("supportedActions") or [] if isinstance(a, dict)}
        split_lines = []
        for gid, quantity in sorted(own_counts.items()):
            matches = [n for n in nodes if (n.get("lineItem") or {}).get("id") == gid and n.get("remainingQuantity")]
            if len(matches) != 1 or not str(matches[0].get("id") or "").startswith(
                    "gid://shopify/FulfillmentOrderLineItem/"):
                raise LabelRefused("SHARED_PARCEL")
            split_lines.append({"id": matches[0]["id"], "quantity": quantity})
        if "SPLIT" not in actions:
            raise LabelRefused("SHARED_PARCEL")
        return {"action": "SPLIT", "fulfillment_order_gid": chosen["id"], "split_lines": split_lines}
    if not exact and not containing:
        raise LabelRefused("ORDER_CHANGED_IN_SHOPIFY")
    # Two fulfilment orders could each be this parcel: never guess.
    raise LabelRefused("SHARED_PARCEL")


def label_from_fulfilments(order: Any, line_gids: set[str], *, label_gid: str | None = None,
                           since: datetime | None = None) -> dict[str, Any] | None:
    """The Shopify fulfilment that carries a label for these lines (or one exact label).

    Used to resolve an unclear purchase and to confirm a void. Returns the
    label id, tracking, whether the label itself is voided (``voided``: only
    ``LABEL_VOIDED``) and whether its fulfilment is cancelled (``cancelled``,
    which alone does NOT mean the label was voided or refunded).
    A label whose fulfilment was cancelled but which was not voided is still a
    bought, paid label, so it is kept when looking for this parcel's label.
    """

    found: list[dict[str, Any]] = []
    for entry in _shopify_labels(order):
        if label_gid is not None:
            if entry["label_gid"] != label_gid:
                continue
        elif (entry["voided"] or entry["lines"] != line_gids
              or (since is not None and (entry["created_at"] is None or entry["created_at"] < since))):
            continue
        found.append(entry)
    return found[0] if len(found) == 1 else None


def _shopify_labels(order: Any) -> list[dict[str, Any]]:
    """Every fulfilment on a Shopify order that carries a Shopify label."""

    if not isinstance(order, dict):
        return []
    entries: list[dict[str, Any]] = []
    for fulfilment in order.get("fulfillments") or []:
        if not isinstance(fulfilment, dict):
            continue
        gid = (fulfilment.get("shippingLabel") or {}).get("id")
        if not isinstance(gid, str) or not gid.startswith("gid://shopify/ShippingLabel/"):
            continue
        lines = {(n.get("lineItem") or {}).get("id")
                 for n in ((fulfilment.get("fulfillmentLineItems") or {}).get("nodes") or []) if isinstance(n, dict)}
        tracking = next((t for t in fulfilment.get("trackingInfo") or [] if isinstance(t, dict)), {})
        entries.append({
            "label_gid": gid,
            "lines": lines,
            "voided": fulfilment.get("displayStatus") == LABEL_VOIDED,
            "cancelled": (fulfilment.get("displayStatus") in CANCELLED_FULFILMENT
                          or fulfilment.get("status") in CANCELLED_FULFILMENT),
            "carrier": str(tracking.get("company") or "").strip() or None,
            "tracking_number": str(tracking.get("number") or "").strip() or None,
            "tracking_url": str(tracking.get("url") or "").strip() or None,
            "created_at": _parse_time(fulfilment.get("createdAt")),
        })
    return entries


def not_bought_decision(poll: Mapping[str, Any] | None, order: Any, line_gids: set[str], *,
                        since: datetime) -> tuple[str, dict[str, Any] | None]:
    """What Shopify says about an unclear purchase the founder wants to call "not bought".

    ``poll`` is the purchase result read by id (None when the app never got an
    id). ``order`` is the order with its fulfilments. Returns one of:

    * ``ADOPT`` with the label: Shopify has this parcel's label, so it is
      recorded as bought and Get label stays locked;
    * ``WAIT``: Shopify is still making the label;
    * ``CHECK_BY_HAND``: Shopify shows a live label on these cards the app
      cannot tie to this attempt (never guessed);
    * ``NOT_BOUGHT``: Shopify shows no live label for any of these cards.
    """

    if not isinstance(order, dict) or not line_gids:
        raise LabelRefused("SHOPIFY_UNAVAILABLE", 503)
    if poll is not None:
        if poll.get("status") == "PURCHASED":
            tracking = (poll.get("tracking") or [{}])[0] or {}
            return "ADOPT", {"label_gid": (poll.get("label_ids") or [None])[0],
                             "carrier": tracking.get("company"), "tracking_number": tracking.get("number")}
        if poll.get("status") != "PURCHASE_FAILED":
            return "WAIT", None
    live = [entry for entry in _shopify_labels(order) if not entry["voided"] and entry["lines"] & line_gids]
    if not live:
        return "NOT_BOUGHT", None
    exact = label_from_fulfilments(order, line_gids, since=since)
    if exact is not None and len(live) == 1:
        return "ADOPT", exact
    return "CHECK_BY_HAND", None


def _parse_time(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


_TRACKING_RE = re.compile(r"^[A-Za-z0-9 -]{6,40}$")


def label_view(row: Mapping[str, Any] | None, *, problem: str | None = None) -> dict[str, Any]:
    """One clear state for the screen: GET_LABEL, GETTING, PRINT or PROBLEM.

    Never includes buyer details, Shopify ids or what the label cost.
    """

    if row is not None and row["status"] == "PURCHASED":
        view: dict[str, Any] = {"state": "PRINT", "can_get": False, "can_print": bool(row["shopify_label_gid"])}
        if not row["shopify_label_gid"]:
            view["reason"] = reason("PRINT_FROM_SHOPIFY")
    elif row is not None and row["status"] in ("RESERVED", "SUBMITTED"):
        view = {"state": "GETTING", "can_get": False, "can_print": False}
    elif row is not None and row["status"] == "UNKNOWN":
        view = {"state": "PROBLEM", "can_get": False, "can_print": False, "reason": reason("UNCLEAR")}
    elif problem is not None:
        view = {"state": "PROBLEM", "can_get": False, "can_print": False, "reason": reason(problem)}
    elif row is not None and row["status"] == "FAILED":
        code = str(row["failure_code"] or "PURCHASE_FAILED")
        view = {"state": "PROBLEM", "can_get": True, "can_print": False,
                "reason": reason(code if code in REASONS else "PURCHASE_FAILED")}
    else:
        view = {"state": "GET_LABEL", "can_get": True, "can_print": False}
    if row is not None:
        service = str(row["required_service"])
        view.update({
            "label_id": row["id"],
            "service": service,
            "service_label": SERVICE_LABELS.get(service, service),
            "carrier": row["carrier"] if row["status"] == "PURCHASED" else None,
            "tracking_number": row["tracking_number"] if row["status"] == "PURCHASED" else None,
        })
    return view


# ---------------------------------------------------------------------------
# Database reads and writes
# ---------------------------------------------------------------------------
LINE_SQL = """
select oi.id as order_item_id, oi.order_id, oi.owner_id, o.source, o.status as order_status,
       o.source_reference,
       coalesce(i.source_record->'quick_sell'->>'who_posts','SELF') as who_posts
from tcg.order_items oi
join tcg.orders o on o.id=oi.order_id
join tcg.inventory_items i on i.id=oi.inventory_id and i.owner_id=oi.owner_id
where oi.id=$1 and ($2::uuid is null or oi.owner_id=$2)
"""

# Every card of the same owner, posted by the same party, on the same order:
# that is one parcel and gets one label.
PARCEL_SQL = """
select oi.id as order_item_id, oi.net_sale_minor, i.status as physical_status,
       p.product_type, i.grading_company, i.grade,
       sol.shopify_order_id, sol.shopify_line_item_id,
       f.order_item_id is not null as already_posted, f.tracking_number as posted_tracking,
       f.shopify_fulfillment_gid as posted_fulfilment_gid, f.tracking_source as posted_source
from tcg.order_items oi
join tcg.inventory_items i on i.id=oi.inventory_id and i.owner_id=oi.owner_id
join tcg.catalogue_products p on p.id=i.catalogue_id
left join tcg.order_item_fulfilments f on f.order_item_id=oi.id
left join tcg.shopify_order_item_links sol on sol.order_item_id=oi.id and sol.owner_id=oi.owner_id
where oi.order_id=$1 and oi.owner_id=$2
  and coalesce(i.source_record->'quick_sell'->>'who_posts','SELF')=$3
order by oi.id
"""

LABEL_COLUMNS = """id,order_id,owner_id,who_posts,order_item_ids,attempt_no,shopify_order_id,
  shopify_fulfillment_order_gid,status,required_service,carrier_code,service_code,price_ceiling_minor,
  shopify_result_gid,shopify_label_gid,carrier,tracking_number,tracking_url,charged_minor,failure_code,
  requested_by_user_id,reserved_at,submitted_at,purchased_at,print_count,version"""

LATEST_LABEL_SQL = f"""
select {LABEL_COLUMNS} from tcg.shipping_label_purchases
where order_id=$1 and owner_id=$2 and who_posts=$3
order by attempt_no desc limit 1
"""


def _posted_by_voided_label(item: Mapping[str, Any], latest: Mapping[str, Any] | None) -> bool:
    """True when the only "posted" record is the one a since-voided label created.

    Buying a label makes Shopify's fulfilment, which the posting job records as
    posted. If that label is then voided, the card still needs a label.
    """

    return bool(latest is not None and latest["status"] == "VOIDED" and latest["tracking_number"]
                and item["posted_tracking"] == latest["tracking_number"])


def shopify_bought(parcel: Mapping[str, Any], order_item_id: UUID) -> dict[str, Any] | None:
    """The posted line whose label was bought in Shopify admin, not through the app, or None.

    True only when the card is recorded as posted from Shopify's own fulfilment
    (the posting job's record) and the app has no bought label of its own for
    the parcel. Used to offer Print label; it never leads to a purchase.
    """

    latest = parcel.get("latest")
    if parcel.get("problem") != "ALREADY_POSTED" or (latest is not None and latest["status"] in LIVE_STATUSES):
        return None
    for item in parcel.get("items") or []:
        if item["order_item_id"] == order_item_id and item.get("posted_source") == "SHOPIFY" \
                and str(item.get("posted_fulfilment_gid") or "").startswith("gid://shopify/Fulfillment/"):
            return dict(item)
    return None


def shopify_bought_view(item: Mapping[str, Any]) -> dict[str, Any]:
    """Print label for a label bought in Shopify admin. No ids, no buyer details, no cost."""

    return {"state": "PRINT", "can_get": False, "can_print": True, "bought_in_shopify": True,
            "tracking_number": item.get("posted_tracking")}


def _is_admin(access: Mapping[str, Any]) -> bool:
    return access.get("access_role") == "PLATFORM_ADMIN"


async def _load_parcel(connection: asyncpg.Connection, access: Mapping[str, Any],
                       order_item_id: UUID) -> dict[str, Any]:
    """The caller's parcel for one sold line, with every local check applied.

    Sellers reach only their own lines (a line that is not theirs is "not
    found"); founders reach any. Raises LabelRefused with a plain reason.
    """

    admin = _is_admin(access)
    line = await connection.fetchrow(LINE_SQL, order_item_id, None if admin else access["owner_id"])
    if line is None:
        raise HTTPException(404, "Sold card not found")
    latest = None
    if line["source"] == "SHOPIFY":
        latest = await connection.fetchrow(LATEST_LABEL_SQL, line["order_id"], line["owner_id"], line["who_posts"])
    parcel: dict[str, Any] = {"line": dict(line), "latest": dict(latest) if latest else None, "problem": None}
    who_posts = "DROP_RATE" if line["who_posts"] == "DROP_RATE" else "SELF"
    parcel["who_posts"] = who_posts
    if line["source"] != "SHOPIFY":
        parcel["problem"] = "EBAY_ORDER"
        return parcel
    if who_posts == "DROP_RATE" and not admin:
        parcel["problem"] = "DROP_RATE_POSTS"
        return parcel
    if who_posts == "SELF" and not admin and line["owner_id"] != access["owner_id"]:  # pragma: no cover
        raise HTTPException(404, "Sold card not found")
    items = [dict(row) for row in await connection.fetch(
        PARCEL_SQL, line["order_id"], line["owner_id"], line["who_posts"])]
    parcel["items"] = items
    if line["order_status"] != "PAID":
        parcel["problem"] = "ORDER_NOT_PAID"
    elif any(item["physical_status"] != "SOLD" for item in items):
        parcel["problem"] = "CARD_NOT_SOLD"
    elif any(not item["shopify_order_id"] or not item["shopify_line_item_id"]
             or str(item["shopify_order_id"]) != str(line["source_reference"]) for item in items):
        parcel["problem"] = "ORDER_NOT_LINKED"
    elif any(item["already_posted"] and not _posted_by_voided_label(item, latest) for item in items):
        parcel["problem"] = "ALREADY_POSTED"
    if parcel["problem"]:
        return parcel
    if who_posts == "SELF":
        address = await connection.fetchrow(
            f"select {ADDRESS_COLUMNS} from tcg.owner_posting_addresses where owner_id=$1", line["owner_id"])
        parcel["origin"] = origin_address(address)
        if parcel["origin"] is None:
            parcel["problem"] = "ADDRESS_MISSING"
    else:
        # Drop Rate posts from the Shopify location the order is assigned to.
        parcel["origin"] = None
    return parcel


def _no_label_if_untracked(parcel: dict[str, Any], untracked: set[UUID], order_item_id: UUID) -> None:
    """Refuse a label the buyer's untracked option does not need. Other refusals keep their own reason."""

    if order_item_id in untracked and parcel["problem"] in (None, "ADDRESS_MISSING"):
        parcel["problem"] = "UNTRACKED_POSTAGE"


def drop_unbought_states(states: dict[UUID, dict[str, Any]], untracked: set[UUID]) -> set[UUID]:
    """Remove "Get label" states for untracked cards; return those whose label is bought or in progress."""

    live = {item_id for item_id in untracked if item_id in states
            and (states[item_id]["state"] in ("GETTING", "PRINT")
                 or (states[item_id].get("reason") or {}).get("code") == "UNCLEAR")}
    for item_id in untracked - live:
        states.pop(item_id, None)
    return live


async def _profiles(connection: asyncpg.Connection, owner_ids: list[UUID]) -> dict[str, dict[str, Any]]:
    rows = await connection.fetch(
        """select owner_id,profile_key,weight_value,weight_unit,active,package_length_mm,package_width_mm,
                  package_height_mm,empty_package_weight_grams
           from tcg.shopify_shipping_profiles
           where owner_id=any($1::uuid[]) and profile_key in ('RAW_CARD','GRADED_CARD')""", owner_ids)
    chosen: dict[str, dict[str, Any]] = {}
    for owner_id in owner_ids:  # first owner in the list wins
        for row in rows:
            if row["owner_id"] == owner_id:
                chosen.setdefault(row["profile_key"], dict(row))
    return chosen


def _today_start(now: datetime | None = None) -> datetime:
    now = now or datetime.now(timezone.utc)
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


async def _check_caps(connection: asyncpg.Connection, settings: LabelSettings, estimate_minor: int) -> None:
    usage = await connection.fetchrow("select labels,spend_minor from tcg.shipping_label_daily_usage($1)",
                                      _today_start())
    if int(usage["labels"]) + 1 > settings.daily_max_labels:
        raise LabelRefused("DAILY_LABEL_LIMIT")
    if int(usage["spend_minor"]) + estimate_minor > settings.daily_max_spend_minor:
        raise LabelRefused("DAILY_SPEND_LIMIT")


async def _reserve(connection: asyncpg.Connection, settings: LabelSettings, parcel: Mapping[str, Any],
                   selection: Mapping[str, Any], fulfilment_order_gid: str, user_id: UUID) -> dict[str, Any] | None:
    """Reserve the attempt. Returns None when another attempt already holds it."""

    line = parcel["line"]
    # One reservation at a time, so the daily caps cannot be passed by a race.
    await connection.execute("select pg_advisory_xact_lock(hashtext('tcg.shipping-label-reserve'))")
    await _check_caps(connection, settings, int(selection["cost_estimate_minor"]))
    try:
        async with connection.transaction():
            row = await connection.fetchrow(
                f"""insert into tcg.shipping_label_purchases(
                      order_id,owner_id,who_posts,order_item_ids,attempt_no,shopify_order_id,
                      shopify_fulfillment_order_gid,required_service,carrier_code,service_code,
                      price_ceiling_minor,requested_by_user_id)
                    values($1,$2,$3,$4::uuid[],
                      (select coalesce(max(attempt_no),0)+1 from tcg.shipping_label_purchases
                       where order_id=$1 and owner_id=$2 and who_posts=$3),
                      $5,$6,$7,$8,$9,$10,$11)
                    returning {LABEL_COLUMNS}""",
                line["order_id"], line["owner_id"], parcel["who_posts"],
                [item["order_item_id"] for item in parcel["items"]], str(line["source_reference"]),
                fulfilment_order_gid, selection["service"], selection["carrier_code"],
                selection["service_code"], int(selection["cost_estimate_minor"]), user_id)
    except asyncpg.UniqueViolationError:
        return None
    return dict(row)


async def _move(pool: Any, user_id: UUID, request_id: str, label_id: UUID, expected: tuple[str, ...],
                status: str, **fields: Any) -> dict[str, Any] | None:
    """Move a journal row to a new state, only from one of the expected states."""

    stamp = {"SUBMITTED": "submitted_at", "PURCHASED": "purchased_at", "FAILED": "failed_at",
             "UNKNOWN": "unknown_at"}[status]
    allowed = {"shopify_result_gid", "shopify_label_gid", "carrier", "tracking_number", "tracking_url",
               "failure_code"}
    assignments, params = [f"status=${3}", f"{stamp}=clock_timestamp()", "version=version+1", "updated_at=now()"], \
        [label_id, list(expected), status]
    for column, value in fields.items():
        if column not in allowed:  # pragma: no cover - programming error
            raise ValueError(column)
        if value is not None:
            params.append(value)
            assignments.append(f"{column}=coalesce({column},${len(params)})")
    async with user_connection(pool, user_id, request_id) as connection:
        row = await connection.fetchrow(
            f"""update tcg.shipping_label_purchases set {', '.join(assignments)}
                where id=$1 and status=any($2::text[]) returning {LABEL_COLUMNS}""", *params)
    return dict(row) if row else None


async def _reload(pool: Any, user_id: UUID, request_id: str, label_id: UUID) -> dict[str, Any]:
    async with user_connection(pool, user_id, request_id) as connection:
        row = await connection.fetchrow(
            f"select {LABEL_COLUMNS} from tcg.shipping_label_purchases where id=$1", label_id)
    if row is None:  # pragma: no cover - hidden by RLS
        raise HTTPException(404, "Label not found")
    return dict(row)


# ---------------------------------------------------------------------------
# Founder alerts
# ---------------------------------------------------------------------------
ALERT_TEXT = {
    "LABEL_FAILED": ("Label could not be bought",
                     "A label purchase failed in the app. Nothing was charged for this attempt.",
                     "Check the reason in Labels bought, then send the seller a label by hand if needed."),
    "LABEL_UNKNOWN": ("Label purchase unclear",
                      "The app could not confirm whether Shopify bought a label. It will not buy again by itself.",
                      "Open the order in Shopify admin. If no label was bought, mark it Not bought in Labels "
                      "bought (the app checks Shopify first and keeps any label it finds); if one was, the app "
                      "picks it up on the next check."),
    "LABEL_REFUSED": ("Label refused before purchase",
                      "The app refused to buy a label because the required service is not set up or not offered.",
                      "Send the seller a label by hand and check the label service settings."),
    "LABEL_CARRIER_UNEXPECTED": ("Label carrier is not the one asked for",
                                 "Shopify bought a label whose carrier name is not the expected one.",
                                 "Check the label in Shopify admin and void it there if it is wrong."),
    "LABEL_COST_ABOVE_CEILING": ("Label cost more than its estimate",
                                 "A label's recorded cost is above the estimate set for its service. Shopify "
                                 "gives no price before buying, so this can only be seen afterwards.",
                                 "Check the service codes and package sizes, or raise the estimate."),
}


async def _record_sent_in_shopify(pool: Any, request_id: str, order_item_id: UUID) -> bool:
    """Record "posted" now for a card Shopify already shows as sent. Best effort; never raises.

    The same read-only check the 15-minute posting job runs, for this one card,
    as the system account. True only when a posting row was written just now.
    Never buys, never changes Shopify.
    """

    actor = get_settings().catalogue_maintenance_actor_user_id
    if not actor:
        return False
    try:
        from .order_posting import detect_posted_from_shopify
        found = await detect_posted_from_shopify(pool, UUID(str(actor)), f"{request_id}:label-sent",
                                                 limit=1, only_item=order_item_id)
        return found["posted"] == 1
    except Exception as exc:  # noqa: BLE001 - the plain refusal still stands
        log.warning("SHIPPING_LABEL_SENT_CHECK_FAILED type=%s", type(exc).__name__)
        return False


async def alert_founder(pool: Any, acting_user_id: UUID, acting_is_admin: bool, request_id: str, *, code: str,
                        order_reference: str, label_id: UUID | None, detail_code: str = "") -> None:
    """Raise a founder alert. Best effort; never raises; never includes buyer details."""

    from .shopify_pipeline import flag_order_for_founder

    actor = get_settings().catalogue_maintenance_actor_user_id
    actor_id = UUID(str(actor)) if actor else (acting_user_id if acting_is_admin else None)
    if actor_id is None:
        log.error("SHIPPING_LABEL_ALERT_NO_ACTOR code=%s", code)
        return
    title, detail, action = ALERT_TEXT[code]
    try:
        async with user_connection(pool, actor_id, f"{request_id}:label-alert") as connection:
            await flag_order_for_founder(
                connection, code=code, order_reference=order_reference,
                dedupe_suffix=str(label_id or detail_code or "refused"),
                title=title, detail=detail, recommended_action=action,
                metadata={"label_purchase_id": str(label_id) if label_id else None, "reason": detail_code or None})
    except Exception as exc:  # noqa: BLE001 - an alert must never break the request
        log.error("SHIPPING_LABEL_ALERT_FAILED code=%s type=%s", code, type(exc).__name__)


# ---------------------------------------------------------------------------
# Shopify
# ---------------------------------------------------------------------------
def _client() -> ShopifyAdminClient:
    settings = get_settings()
    if not all((settings.shopify_shop_domain, settings.shopify_client_id,
                settings.shopify_client_secret, settings.shopify_api_version)):
        raise LabelRefused("SHOPIFY_NOT_CONNECTED", 503)
    try:
        ensure_label_api_version(settings.shopify_api_version)
    except ValueError as exc:
        raise LabelRefused("SHOPIFY_NOT_CONNECTED", 503) from exc
    return ShopifyAdminClient(shop_domain=settings.shopify_shop_domain, client_id=settings.shopify_client_id,
                              client_secret=settings.shopify_client_secret,
                              api_version=settings.shopify_api_version)


async def _read(client: ShopifyAdminClient, query: str, variables: dict[str, Any]) -> dict[str, Any]:
    try:
        return await client.graphql(query=query, variables=variables)
    except ShopifyApiError as exc:
        log.warning("SHIPPING_LABEL_SHOPIFY_READ_FAILED type=%s status=%s", type(exc).__name__, exc.status_code)
        raise LabelRefused("SHOPIFY_UNAVAILABLE", 503) from exc


async def _fulfilment_order_for(client: ShopifyAdminClient, settings: LabelSettings, order_gid: str,
                                own_counts: Mapping[str, int]) -> str:
    """The parcel's own fulfilment order, splitting it out first when allowed."""

    plan = plan_parcel((await _read(client, LABEL_ORDER_QUERY, {"orderId": order_gid})).get("order"),
                       order_gid, own_counts)
    if plan["action"] == "READY":
        return plan["fulfillment_order_gid"]
    if not settings.split_enabled:
        raise LabelRefused("SHARED_PARCEL")
    try:
        data = await client.graphql(query=SPLIT_MUTATION, variables={"splits": [{
            "fulfillmentOrderId": plan["fulfillment_order_gid"],
            "fulfillmentOrderLineItems": plan["split_lines"]}]})
        errors = (data.get("fulfillmentOrderSplit") or {}).get("userErrors") or []
    except ShopifyApiError as exc:
        # Unclear whether Shopify split it: read again below and decide from what is there.
        log.warning("SHIPPING_LABEL_SPLIT_UNCLEAR type=%s status=%s", type(exc).__name__, exc.status_code)
        errors = []
    if errors:
        log.warning("SHIPPING_LABEL_SPLIT_REFUSED codes=%s",
                    ",".join(sorted({str((e or {}).get("code") or "UNKNOWN")[:40] for e in errors
                                     if isinstance(e, dict)})))
        raise LabelRefused("SHARED_PARCEL")
    again = plan_parcel((await _read(client, LABEL_ORDER_QUERY, {"orderId": order_gid})).get("order"),
                        order_gid, own_counts)
    if again["action"] != "READY":
        raise LabelRefused("SHARED_PARCEL")
    return again["fulfillment_order_gid"]


async def _advance(pool: Any, user_id: UUID, admin: bool, request_id: str, row: dict[str, Any],
                   client: ShopifyAdminClient | None, *, polls: int = 1) -> dict[str, Any]:
    """Move an open journal row forward by READING Shopify. Never buys."""

    now = datetime.now(timezone.utc)
    if row["status"] == "RESERVED":
        if now - row["reserved_at"] < RESERVED_STALE_AFTER:
            return row
        moved = await _move(pool, user_id, request_id, row["id"], ("RESERVED",), "UNKNOWN",
                            failure_code="NO_ANSWER_RECORDED")
        row = moved or await _reload(pool, user_id, request_id, row["id"])
        if moved:
            await alert_founder(pool, user_id, admin, request_id, code="LABEL_UNKNOWN",
                                order_reference=row["shopify_order_id"], label_id=row["id"])
    if row["status"] not in ("SUBMITTED", "UNKNOWN"):
        return row
    try:
        client = client or _client()
    except LabelRefused:
        return row
    if row["shopify_result_gid"]:
        for attempt in range(max(1, polls)):
            if attempt:
                await asyncio.sleep(POLL_INTERVAL_SECONDS)
            try:
                info = await poll_shopify_label_result(client, row["shopify_result_gid"])
            except ShopifyApiError as exc:
                log.warning("SHIPPING_LABEL_POLL_FAILED type=%s status=%s", type(exc).__name__, exc.status_code)
                break
            if info["status"] == "PURCHASED":
                return await _record_purchased(pool, user_id, admin, request_id, row, {
                    "label_gid": (info["label_ids"] or [None])[0],
                    "carrier": (info["tracking"] or [{}])[0].get("company"),
                    "tracking_number": (info["tracking"] or [{}])[0].get("number"),
                })
            if info["status"] == "PURCHASE_FAILED":
                code = (info["error_codes"] or ["PURCHASE_FAILED"])[0]
                moved = await _move(pool, user_id, request_id, row["id"], ("SUBMITTED", "UNKNOWN"), "FAILED",
                                    failure_code=code)
                if moved:
                    await alert_founder(pool, user_id, admin, request_id, code="LABEL_FAILED",
                                        order_reference=row["shopify_order_id"], label_id=row["id"],
                                        detail_code=code)
                return moved or await _reload(pool, user_id, request_id, row["id"])
        if row["status"] == "SUBMITTED" and row["submitted_at"] and now - row["submitted_at"] > SUBMITTED_UNKNOWN_AFTER:
            moved = await _move(pool, user_id, request_id, row["id"], ("SUBMITTED",), "UNKNOWN",
                                failure_code="STILL_PENDING")
            if moved:
                await alert_founder(pool, user_id, admin, request_id, code="LABEL_UNKNOWN",
                                    order_reference=row["shopify_order_id"], label_id=row["id"])
                return moved
        return row
    # UNKNOWN with no Shopify purchase id: look for the label on the order itself.
    try:
        order_gid = canonical_shopify_order_gid(row["shopify_order_id"])
        data = await client.graphql(query=LABEL_FULFILMENTS_QUERY, variables={"id": order_gid})
    except (ValueError, ShopifyApiError) as exc:
        log.warning("SHIPPING_LABEL_RESOLVE_READ_FAILED type=%s", type(exc).__name__)
        return row
    try:
        line_gids = await _line_gids(pool, user_id, request_id, row)
    except ValueError:
        return row
    found = label_from_fulfilments(data.get("order"), line_gids, since=row["reserved_at"] - timedelta(seconds=30))
    if found is None:
        return row
    return await _record_purchased(pool, user_id, admin, request_id, row, found)


async def _line_gids(pool: Any, user_id: UUID, request_id: str, row: Mapping[str, Any]) -> set[str]:
    """The Shopify line ids of the cards in a label attempt. Raises ValueError if any is missing."""

    async with user_connection(pool, user_id, request_id) as connection:
        line_refs = await connection.fetch(
            """select shopify_line_item_id from tcg.shopify_order_item_links
               where order_item_id=any($1::uuid[]) and owner_id=$2""", row["order_item_ids"], row["owner_id"])
    line_gids = {canonical_shopify_line_gid(r["shopify_line_item_id"]) for r in line_refs}
    if not line_gids or len(line_refs) < len(row["order_item_ids"]):
        raise ValueError("Every card in the parcel must be linked to its Shopify line")
    return line_gids


async def _record_purchased(pool: Any, user_id: UUID, admin: bool, request_id: str, row: dict[str, Any],
                            found: Mapping[str, Any]) -> dict[str, Any]:
    tracking = str(found.get("tracking_number") or "").strip()
    carrier = str(found.get("carrier") or "").strip()[:60] or None
    url = str(found.get("tracking_url") or "")
    moved = await _move(
        pool, user_id, request_id, row["id"], ("SUBMITTED", "UNKNOWN"), "PURCHASED",
        shopify_label_gid=found.get("label_gid"), carrier=carrier,
        tracking_number=tracking if _TRACKING_RE.fullmatch(tracking) else None,
        tracking_url=url if url.startswith("https://") else None)
    if moved is None:
        return await _reload(pool, user_id, request_id, row["id"])
    log.info("SHIPPING_LABEL_PURCHASED label_id=%s service=%s", moved["id"], moved["required_service"])
    expected = label_settings().carrier_name.casefold()
    if carrier and expected not in carrier.casefold():
        await alert_founder(pool, user_id, admin, request_id, code="LABEL_CARRIER_UNEXPECTED",
                            order_reference=moved["shopify_order_id"], label_id=moved["id"])
    return moved


# ---------------------------------------------------------------------------
# Get label / status / print
# ---------------------------------------------------------------------------
async def get_label(pool: Any, user_id: UUID, request_id: str, order_item_id: UUID, *,
                    client: ShopifyAdminClient | None = None) -> dict[str, Any]:
    """Buy this parcel's label at most once and report one clear state. Idempotent."""

    if not labels_enabled():
        raise _refuse("LABELS_OFF")
    settings = label_settings()
    order_reference = ""
    # Default OFF: reads nothing. Its own connection, so before the one below.
    untracked = await untracked_order_items(pool, request_id, [order_item_id])
    try:
        async with user_connection(pool, user_id, request_id) as connection:
            access = await current_access_context(connection)
            admin = _is_admin(access)
            parcel = await _load_parcel(connection, access, order_item_id)
            _no_label_if_untracked(parcel, untracked, order_item_id)
            order_reference = str(parcel["line"]["source_reference"])
            latest = parcel["latest"]
            if latest is None or latest["status"] not in LIVE_STATUSES:
                if parcel["problem"]:
                    raise LabelRefused(parcel["problem"])
                selection = service_selection(parcel_service([i["net_sale_minor"] for i in parcel["items"]]), settings)
                owners = [parcel["line"]["owner_id"]]
                if parcel["who_posts"] == "DROP_RATE":
                    owners.insert(0, access["owner_id"])
                package = parcel_package(parcel["items"], await _profiles(connection, owners), settings)
                await _check_caps(connection, settings, int(selection["cost_estimate_minor"]))
        if latest is not None and latest["status"] in LIVE_STATUSES:
            # Already reserved, bought or unresolved: report it, read Shopify, never buy.
            return {"label": label_view(await _advance(pool, user_id, admin, request_id, latest, client,
                                                       polls=POLL_ATTEMPTS))}

        order_gid = canonical_shopify_order_gid(order_reference)
        own_counts = Counter(canonical_shopify_line_gid(i["shopify_line_item_id"]) for i in parcel["items"])
        client = client or _client()
        fulfilment_order_gid = await _fulfilment_order_for(client, settings, order_gid, own_counts)
        if selection.get("buyer_choice"):
            chosen = (await _read(client, BUYER_METHOD_QUERY, {"id": fulfilment_order_gid})).get("node")
            if not buyer_method_matches(selection["service"], chosen, fulfilment_order_gid):
                raise LabelRefused("SERVICE_NOT_SET_UP")
        shipment = ConfirmedShipment(
            fulfillment_order_gid=fulfilment_order_gid,
            shipping_datetime=datetime.now(timezone.utc) + SHIP_IN,
            total_packed_weight_grams=package["total_weight_grams"],
            length_cm=package["length_cm"], width_cm=package["width_cm"], height_cm=package["height_cm"],
            package_empty_weight_grams=package["empty_weight_grams"],
            origin_address=parcel["origin"],
            carrier_code=selection["carrier_code"], service_code=selection["service_code"],
            # Shopify gives no quote, so this is the configured estimate (must be > 0).
            confirmed_charge_minor=int(selection["cost_estimate_minor"]),
            purchase_journal_reserved=True, physical_custody_verified=True,
            package_type=PACKAGE_TYPE,
            use_buyer_service=bool(selection.get("buyer_choice")),
        )
        try:
            build_confirmed_label_input(shipment)  # validate before anything is reserved
        except ValueError as exc:
            raise LabelRefused("PACKAGING_MISSING") from exc

        async with user_connection(pool, user_id, request_id) as connection:
            row = await _reserve(connection, settings, parcel, selection, fulfilment_order_gid, user_id)
            if row is None:
                other = await connection.fetchrow(
                    f"""select {LABEL_COLUMNS} from tcg.shipping_label_purchases
                        where order_id=$1 and owner_id=$2 and who_posts=$3 and status=any($4::text[])""",
                    parcel["line"]["order_id"], parcel["line"]["owner_id"], parcel["who_posts"], list(LIVE_STATUSES))
        if row is None:
            # Another tap got there first (or Shopify's fulfilment order is already taken).
            if other is None:
                raise LabelRefused("SHARED_PARCEL")
            return {"label": label_view(dict(other))}
    except LabelRefused as exc:
        if exc.code == "ORDER_CHANGED_IN_SHOPIFY" and await _record_sent_in_shopify(pool, request_id, order_item_id):
            # Shopify already has this card's parcel as sent (a label bought in Shopify admin):
            # it is now recorded as posted, so say so instead of "do not post it".
            return await label_status(pool, user_id, request_id, order_item_id, client=client)
        if exc.code == "SERVICE_NOT_SET_UP" and order_reference:
            # The seller cannot fix this; tell the founder rather than buy something else.
            await alert_founder(pool, user_id, False, request_id, code="LABEL_REFUSED",
                                order_reference=order_reference, label_id=None, detail_code=exc.code)
        raise _refuse(exc.code, exc.status_code) from exc
    except ValueError as exc:
        raise _refuse("ORDER_NOT_LINKED") from exc

    # The attempt is now committed as RESERVED. This is the only call that can charge.
    try:
        result_gid = await purchase_confirmed_shopify_label(client, shipment)
    except LabelPurchaseRefused as exc:
        shopify_code = (exc.codes or ["UNKNOWN"])[0]
        code = "SERVICE_NOT_OFFERED" if shopify_code in ("RATES_NOT_FOUND", "CARRIER_NOT_SUPPORTED") \
            else "SHOPIFY_LABELS_NOT_READY" if shopify_code == "TERMS_OF_SERVICE_NOT_ACCEPTED" \
            else "SHOPIFY_REFUSED"
        log.warning("SHIPPING_LABEL_REFUSED_BY_SHOPIFY label_id=%s codes=%s", row["id"], ",".join(exc.codes))
        row = await _move(pool, user_id, request_id, row["id"], ("RESERVED",), "FAILED", failure_code=code) or row
        await alert_founder(pool, user_id, admin, request_id, code="LABEL_FAILED",
                            order_reference=order_reference, label_id=row["id"], detail_code=shopify_code)
        return {"label": label_view(row)}
    except Exception as exc:  # noqa: BLE001 - anything unclear must NOT be read as "not bought"
        definite = (isinstance(exc, ShopifyApiError) and exc.status_code is not None
                    and 400 <= exc.status_code < 500 and exc.status_code not in (408, 429))
        log.error("SHIPPING_LABEL_PURCHASE_%s label_id=%s type=%s",
                  "REJECTED" if definite else "UNCLEAR", row["id"], type(exc).__name__)
        if definite:
            row = await _move(pool, user_id, request_id, row["id"], ("RESERVED",), "FAILED",
                              failure_code="SHOPIFY_REFUSED") or row
        else:
            row = await _move(pool, user_id, request_id, row["id"], ("RESERVED",), "UNKNOWN",
                              failure_code="NO_CLEAR_ANSWER") or row
        await alert_founder(pool, user_id, admin, request_id,
                            code="LABEL_FAILED" if definite else "LABEL_UNKNOWN",
                            order_reference=order_reference, label_id=row["id"])
        return {"label": label_view(row)}
    moved = await _move(pool, user_id, request_id, row["id"], ("RESERVED",), "SUBMITTED",
                        shopify_result_gid=result_gid)
    if moved is None:
        # The row left RESERVED while Shopify was answering (e.g. the background
        # check marked it UNKNOWN). Keep Shopify's purchase id whatever the state,
        # so the purchase is resolved by its id and never by guessing.
        moved = await _keep_result_gid(pool, user_id, admin, request_id, row["id"], result_gid)
    row = await _advance(pool, user_id, admin, request_id, moved, client, polls=POLL_ATTEMPTS)
    return {"label": label_view(row)}


async def _keep_result_gid(pool: Any, user_id: UUID, admin: bool, request_id: str, label_id: UUID,
                           result_gid: str) -> dict[str, Any]:
    """Store Shopify's purchase id on the row in any state (written once; never overwritten)."""

    async with user_connection(pool, user_id, request_id) as connection:
        row = await connection.fetchrow(
            f"""update tcg.shipping_label_purchases
                set shopify_result_gid=coalesce(shopify_result_gid,$2),version=version+1,updated_at=now()
                where id=$1 returning {LABEL_COLUMNS}""", label_id, result_gid)
    if row is None:  # pragma: no cover - hidden by RLS
        return await _reload(pool, user_id, request_id, label_id)
    row = dict(row)
    log.warning("SHIPPING_LABEL_RESULT_ID_KEPT label_id=%s status=%s", row["id"], row["status"])
    if row["status"] not in LIVE_STATUSES:
        # Shopify was asked to buy for an attempt already closed: a label may
        # exist that nothing here locks. The founder must check now.
        await alert_founder(pool, user_id, admin, request_id, code="LABEL_UNKNOWN",
                            order_reference=row["shopify_order_id"], label_id=row["id"],
                            detail_code="RESULT_AFTER_CLOSE")
    return row


async def label_status(pool: Any, user_id: UUID, request_id: str, order_item_id: UUID, *,
                       client: ShopifyAdminClient | None = None) -> dict[str, Any]:
    """The parcel's current label state; finishes a pending purchase by reading Shopify."""

    if not labels_enabled():
        raise _refuse("LABELS_OFF")
    untracked = await untracked_order_items(pool, request_id, [order_item_id])
    async with user_connection(pool, user_id, request_id) as connection:
        access = await current_access_context(connection)
        parcel = await _load_parcel(connection, access, order_item_id)
    _no_label_if_untracked(parcel, untracked, order_item_id)
    latest = parcel["latest"]
    if latest is not None and latest["status"] in ("RESERVED", "SUBMITTED", "UNKNOWN"):
        latest = await _advance(pool, user_id, _is_admin(access), request_id, latest, client)
    live = latest is not None and latest["status"] in LIVE_STATUSES
    outside = shopify_bought({**parcel, "latest": latest}, order_item_id)
    if outside is not None:
        return {"label": shopify_bought_view(outside)}
    return {"label": label_view(latest, problem=None if live else parcel["problem"])}


def _document_host_allowed(url: str, hosts: tuple[str, ...]) -> bool:
    """Only https links on a configured host. No hosts configured = nothing is fetched."""

    parts = urlsplit(url)
    host = (parts.hostname or "").casefold()
    if parts.scheme != "https" or not host or not hosts:
        return False
    return any(host == allowed or host.endswith("." + allowed) for allowed in hosts)


async def fetch_document(url: str) -> tuple[bytes, str]:
    """Download one label document. The link is never logged or stored."""

    async with httpx.AsyncClient(timeout=20, follow_redirects=False) as http:
        response = await http.get(url)
    if response.status_code != 200 or len(response.content) > MAX_DOCUMENT_BYTES or not response.content:
        raise ShopifyApiError("Label document unavailable", status_code=response.status_code)
    return response.content, response.headers.get("content-type", "")


async def label_document(pool: Any, user_id: UUID, request_id: str, order_item_id: UUID, *,
                         client: ShopifyAdminClient | None = None) -> Response:
    """Return the bought label's document. Reads only: printing never buys."""

    if not labels_enabled():
        raise _refuse("LABELS_OFF")
    async with user_connection(pool, user_id, request_id) as connection:
        access = await current_access_context(connection)
        parcel = await _load_parcel(connection, access, order_item_id)
    row = parcel["latest"]
    outside = shopify_bought(parcel, order_item_id)
    if outside is not None:
        # Bought in Shopify admin: there is no row of ours, so nothing is counted or changed.
        row = {"id": order_item_id, "shopify_label_gid": None}
    elif parcel["problem"] in ("EBAY_ORDER", "DROP_RATE_POSTS") or row is None or row["status"] != "PURCHASED":
        raise _refuse("LABEL_NOT_READY")
    elif not row["shopify_label_gid"]:
        raise _refuse("PRINT_FROM_SHOPIFY")
    settings = label_settings()
    try:
        client = client or _client()
        label_gid = row["shopify_label_gid"]
        if outside is not None:
            label_gid = await read_fulfilment_label_gid(
                client, outside["posted_fulfilment_gid"], order_reference=outside["shopify_order_id"],
                line_reference=outside["shopify_line_item_id"])
            if label_gid is None:
                raise LabelRefused("NO_SHOPIFY_LABEL", 404)
        label = await read_shopify_label(client, label_gid)
        if not settings.document_hosts:
            # Fail closed: with no allowed hosts the server fetches nothing. Log
            # only the host names Shopify used (never a full link) so the owner
            # can set TCG_SHOPIFY_LABEL_DOCUMENT_HOSTS.
            seen = sorted({urlsplit(d["url"]).hostname or "" for d in (label or {}).get("documents", [])})
            log.warning("SHIPPING_LABEL_DOCUMENT_HOSTS_NOT_SET label_id=%s seen_hosts=%s",
                        row["id"], ",".join(seen)[:200])
            raise LabelRefused("LABEL_HOSTS_NOT_SET", 503)
        documents = [d for d in (label or {}).get("documents", [])
                     if d["type"] == "LABEL" and d["format"] in DOCUMENT_TYPES
                     and _document_host_allowed(d["url"], settings.document_hosts)]
        documents.sort(key=lambda d: list(DOCUMENT_TYPES).index(d["format"]))
        if not documents:
            raise ShopifyApiError("No printable label document")
        content, _ = await fetch_document(documents[0]["url"])
    except LabelRefused as exc:
        raise _refuse(exc.code, exc.status_code) from exc
    except (ShopifyApiError, httpx.HTTPError, ValueError) as exc:
        # Never log the link or the error text: both can carry buyer details.
        log.warning("SHIPPING_LABEL_DOCUMENT_UNAVAILABLE label_id=%s type=%s", row["id"], type(exc).__name__)
        raise _refuse("LABEL_UNAVAILABLE", 502) from exc
    if outside is None:
        async with user_connection(pool, user_id, request_id) as connection:
            await connection.execute(
                """update tcg.shipping_label_purchases
                   set print_count=print_count+1,last_printed_at=clock_timestamp(),version=version+1,updated_at=now()
                   where id=$1 and status='PURCHASED'""", row["id"])
    extension = documents[0]["format"].lower()
    return Response(content=content, media_type=DOCUMENT_TYPES[documents[0]["format"]], headers={
        "Cache-Control": "no-store, private",
        "Content-Disposition": f'inline; filename="drop-rate-label-{row["id"]}.{extension}"',
        "X-Content-Type-Options": "nosniff",
    })


@router.post("/to-ship/{order_item_id}/label")
async def get_label_route(order_item_id: UUID, request: Request,
                          user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Get label: buys the parcel's label once; tapping again never buys again."""

    return jsonable_encoder(await get_label(request.app.state.db_pool, user.user_id,
                                            request.state.request_id, order_item_id))


@router.get("/to-ship/{order_item_id}/label")
async def label_status_route(order_item_id: UUID, request: Request,
                             user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    return jsonable_encoder(await label_status(request.app.state.db_pool, user.user_id,
                                               request.state.request_id, order_item_id))


@router.get("/to-ship/{order_item_id}/label/document")
async def label_document_route(order_item_id: UUID, request: Request,
                               user: Annotated[AuthenticatedUser, Depends(require_user)]) -> Response:
    """Print label: the document itself, sent only to the seller of the card or a founder."""

    return await label_document(request.app.state.db_pool, user.user_id, request.state.request_id, order_item_id)


# ---------------------------------------------------------------------------
# The "to ship" list: one label state per sold line, from the database only
# ---------------------------------------------------------------------------
async def to_ship_label_states(connection: asyncpg.Connection, access: Mapping[str, Any],
                               order_item_ids: list[UUID]) -> dict[UUID, dict[str, Any]]:
    """Label state for each of the caller's listed lines. No Shopify calls.

    Only called while labels are switched on, so the list is unchanged when off.
    """

    states: dict[UUID, dict[str, Any]] = {}
    for order_item_id in order_item_ids:
        try:
            parcel = await _load_parcel(connection, access, order_item_id)
        except HTTPException:
            continue
        if parcel["problem"] in ("DROP_RATE_POSTS", "EBAY_ORDER"):
            continue
        latest = parcel["latest"]
        live = latest is not None and latest["status"] in LIVE_STATUSES
        if parcel["problem"] == "ALREADY_POSTED" and not live:
            outside = shopify_bought(parcel, order_item_id)
            if outside is not None:   # bought in Shopify admin: it can still be printed here
                states[order_item_id] = shopify_bought_view(outside)
            continue
        states[order_item_id] = label_view(latest, problem=None if live else parcel["problem"])
    return states


# ---------------------------------------------------------------------------
# Founder: every label with its cost, void, cost, and unclear purchases
# ---------------------------------------------------------------------------
class VoidRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=3, max_length=500)
    # Tick only after voiding in Shopify admin when Shopify no longer lists the label at all.
    confirm_not_in_shopify: bool = False


class CostRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    amount_minor: int = Field(ge=1, le=100_000, strict=True)
    notes: str = Field(default="", max_length=500)


class ResolveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    outcome: Literal["NOT_BOUGHT", "BOUGHT"]
    reason: str = Field(min_length=3, max_length=500)
    tracking_number: str | None = Field(default=None, max_length=40)

    @field_validator("tracking_number")
    @classmethod
    def _tracking(cls, value: str | None) -> str | None:
        value = (value or "").strip() or None
        if value is not None and not _TRACKING_RE.fullmatch(value):
            raise ValueError("Tracking numbers are 6 to 40 letters, numbers, spaces or dashes")
        return value


# Sold cards Drop Rate posts itself and has not posted yet: the founder gets these labels.
ADMIN_WAITING_SQL = """
select oi.id as order_item_id,o.order_number,o.placed_at,own.display_name as seller,p.name as card_name
from tcg.order_items oi
join tcg.orders o on o.id=oi.order_id and o.source='SHOPIFY' and o.status='PAID'
join tcg.inventory_items i on i.id=oi.inventory_id and i.owner_id=oi.owner_id and i.status='SOLD'
join tcg.catalogue_products p on p.id=i.catalogue_id
join tcg.owners own on own.id=oi.owner_id
left join tcg.order_item_fulfilments f on f.order_item_id=oi.id
where f.order_item_id is null and i.source_record->'quick_sell'->>'who_posts'='DROP_RATE'
  and o.placed_at > now() - interval '60 days'
order by o.placed_at, oi.id
limit 50
"""

ADMIN_LIST_SQL = f"""
select p.id,p.status,p.who_posts,p.required_service,p.attempt_no,p.carrier,p.tracking_number,
       p.price_ceiling_minor,p.charged_minor,p.cost_source,p.failure_code,p.reserved_at,p.purchased_at,
       p.voided_at,p.void_reason,p.print_count,cardinality(p.order_item_ids) as cards,
       o.order_number,own.display_name as seller,
       coalesce((select sum(e.amount_minor) from tcg.shipping_label_cost_entries e
                 where e.label_purchase_id=p.id),0)::bigint as net_cost_entries_minor
from tcg.shipping_label_purchases p
join tcg.orders o on o.id=p.order_id
join tcg.owners own on own.id=p.owner_id
order by p.reserved_at desc
limit $1 offset $2
"""


def _admin_row(row: Mapping[str, Any]) -> dict[str, Any]:
    item = dict(row)
    service = str(item["required_service"])
    item["service_label"] = SERVICE_LABELS.get(service, service)
    # What Drop Rate has paid for this label so far (0 after a void is reversed).
    item["net_cost_minor"] = -int(item.pop("net_cost_entries_minor") or 0)
    item["cost_recorded"] = item["charged_minor"] is not None
    item["can_void"] = item["status"] == "PURCHASED"
    item["can_record_cost"] = item["status"] in ("PURCHASED", "VOIDED") and item["charged_minor"] is None
    item["can_resolve"] = item["status"] == "UNKNOWN"
    return item


@admin_router.get("")
async def list_labels(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)],
                      limit: int = Query(default=50, ge=1, le=200), offset: int = Query(default=0, ge=0)) -> dict:
    """Every label attempt with its cost. Works with the switch off (history stays visible)."""

    waiting: list[dict[str, Any]] = []
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        await require_platform_admin(connection)
        try:
            async with connection.transaction():
                rows = await connection.fetch(ADMIN_LIST_SQL, limit, offset)
                if labels_enabled():
                    access = await current_access_context(connection)
                    lines = await connection.fetch(ADMIN_WAITING_SQL)
                    states = await to_ship_label_states(connection, access, [r["order_item_id"] for r in lines])
                    waiting = [{**dict(r), "label": states[r["order_item_id"]]} for r in lines
                               if r["order_item_id"] in states]
                totals = await connection.fetchrow(
                    """select count(*) filter (where status in ('PURCHASED','VOIDED'))::int as bought,
                              count(*) filter (where status='UNKNOWN')::int as unclear,
                              count(*) filter (where status='PURCHASED' and charged_minor is null)::int as cost_missing,
                              coalesce((select -sum(amount_minor) from tcg.shipping_label_cost_entries),0)::bigint
                                as net_cost_minor
                       from tcg.shipping_label_purchases""")
                today = await connection.fetchrow(
                    "select labels,spend_minor from tcg.shipping_label_daily_usage($1)", _today_start())
        except asyncpg.UndefinedTableError:
            # The migration has not been applied yet: nothing has been bought.
            return {"enabled": labels_enabled(), "installed": False, "items": [], "waiting": [],
                    "totals": None, "today": None}
    settings = label_settings()
    return jsonable_encoder({
        "enabled": labels_enabled(), "installed": True,
        "items": [_admin_row(row) for row in rows],
        "waiting": waiting,
        "totals": dict(totals),
        "today": {"labels": today["labels"], "spend_minor": today["spend_minor"],
                  "max_labels": settings.daily_max_labels, "max_spend_minor": settings.daily_max_spend_minor},
    })


async def _admin_label(connection: asyncpg.Connection, label_id: UUID) -> dict[str, Any]:
    await require_platform_admin(connection)
    row = await connection.fetchrow(
        f"select {LABEL_COLUMNS} from tcg.shipping_label_purchases where id=$1 for update", label_id)
    if row is None:
        raise HTTPException(404, "Label not found")
    return dict(row)


async def _write_cost(connection: asyncpg.Connection, label_id: UUID, kind: str, amount_minor: int,
                      user_id: UUID, notes: str) -> None:
    await connection.execute(
        """insert into tcg.shipping_label_cost_entries(
             label_purchase_id,entry_kind,amount_minor,source_key,recorded_by_user_id,notes)
           values($1,$2,$3,$4,$5,$6) on conflict (label_purchase_id,entry_kind) do nothing""",
        label_id, kind, amount_minor,
        f"label-cost:{label_id}" if kind == "LABEL_COST" else f"label-void:{label_id}", user_id, notes)


async def record_label_cost(pool: Any, user_id: UUID, request_id: str, label_id: UUID,
                            payload: CostRequest) -> dict[str, Any]:
    """Record what Shopify charged for a label, once, against Drop Rate (never the seller)."""

    async with user_connection(pool, user_id, request_id) as connection:
        row = await _admin_label(connection, label_id)
        if row["status"] not in ("PURCHASED", "VOIDED"):
            raise HTTPException(409, "Only a bought label has a cost.")
        if row["charged_minor"] is not None:
            if int(row["charged_minor"]) == payload.amount_minor:
                return {"state": "ALREADY_RECORDED", "charged_minor": payload.amount_minor,
                        "above_ceiling": payload.amount_minor > int(row["price_ceiling_minor"])}
            raise HTTPException(409, "This label's cost is already recorded and cannot be changed here.")
        await connection.execute(
            """update tcg.shipping_label_purchases
               set charged_minor=$2,charged_currency='GBP',cost_source='FOUNDER_FROM_SHOPIFY_BILL',
                   cost_recorded_by_user_id=$3,cost_recorded_at=clock_timestamp(),version=version+1,updated_at=now()
               where id=$1""", label_id, payload.amount_minor, user_id)
        await _write_cost(connection, label_id, "LABEL_COST", -payload.amount_minor, user_id, payload.notes)
        if row["status"] == "VOIDED":
            await _write_cost(connection, label_id, "VOID_REVERSAL", payload.amount_minor, user_id,
                              "Label was already voided.")
    above = payload.amount_minor > int(row["price_ceiling_minor"])
    if above:
        await alert_founder(pool, user_id, True, request_id, code="LABEL_COST_ABOVE_CEILING",
                            order_reference=row["shopify_order_id"], label_id=label_id)
    return {"state": "RECORDED", "charged_minor": payload.amount_minor, "above_ceiling": above}


async def void_label(pool: Any, user_id: UUID, request_id: str, label_id: UUID, payload: VoidRequest, *,
                     client: ShopifyAdminClient | None = None) -> dict[str, Any]:
    """Record a void made in Shopify admin and reverse the label's cost.

    Shopify has no API to void a label, so this checks Shopify shows the label
    itself voided (``LABEL_VOIDED``) before anything is reversed. A label
    Shopify still shows live is refused, and so is one whose fulfilment was
    only cancelled: a cancelled fulfilment does not refund the label, so
    reversing its cost or unlocking a new purchase would pay twice. When the
    app holds Shopify's label id and Shopify does not list it, the void cannot
    be confirmed and is refused. Only a label bought with no Shopify label id
    (the founder marked it bought by hand) can be voided on the founder's word.
    """

    async with user_connection(pool, user_id, request_id) as connection:
        row = await _admin_label(connection, label_id)
    if row["status"] == "VOIDED":
        return {"state": "ALREADY_VOIDED"}
    if row["status"] != "PURCHASED":
        raise HTTPException(409, "Only a bought label can be voided.")
    remote = None
    if row["shopify_label_gid"]:
        try:
            data = await (client or _client()).graphql(
                query=LABEL_FULFILMENTS_QUERY,
                variables={"id": canonical_shopify_order_gid(row["shopify_order_id"])})
        except (LabelRefused, ShopifyApiError, ValueError) as exc:
            raise HTTPException(503, "Shopify could not be checked. Nothing was changed.") from exc
        if not isinstance(data.get("order"), dict):
            raise HTTPException(503, "Shopify could not be checked. Nothing was changed.")
        remote = label_from_fulfilments(data.get("order"), set(), label_gid=row["shopify_label_gid"])
        if remote is None:
            raise HTTPException(409, "Shopify's order does not show this label, so the void cannot be confirmed. "
                                     "Nothing was changed. Check the order in Shopify admin.")
    if remote is not None and not remote["voided"]:
        if remote["cancelled"]:
            raise HTTPException(409, "Shopify shows this parcel's fulfilment cancelled, but the label itself is "
                                     "not voided, so it is still paid for. Void the label in Shopify admin "
                                     "(open the order, then Void label), then record it here.")
        raise HTTPException(409, "Shopify still shows this label as live. Void it in Shopify admin first "
                                 "(open the order, then Void label), then record it here.")
    if remote is None and not payload.confirm_not_in_shopify:
        raise HTTPException(409, "Shopify does not list this label. If you have voided it in Shopify admin, "
                                 "confirm that and record it again.")
    async with user_connection(pool, user_id, request_id) as connection:
        row = await _admin_label(connection, label_id)
        if row["status"] == "VOIDED":
            return {"state": "ALREADY_VOIDED"}
        if row["status"] != "PURCHASED":
            raise HTTPException(409, "Only a bought label can be voided.")
        await connection.execute(
            """update tcg.shipping_label_purchases
               set status='VOIDED',voided_at=clock_timestamp(),voided_by_user_id=$2,void_reason=$3,
                   version=version+1,updated_at=now()
               where id=$1 and status='PURCHASED'""", label_id, user_id, payload.reason.strip())
        reversed_minor = 0
        if row["charged_minor"] is not None and int(row["charged_minor"]) > 0:
            reversed_minor = int(row["charged_minor"])
            await _write_cost(connection, label_id, "VOID_REVERSAL", reversed_minor, user_id, payload.reason.strip())
    return {"state": "VOIDED", "reversed_minor": reversed_minor,
            "confirmed_by": "SHOPIFY" if remote is not None else "FOUNDER"}


async def resolve_unknown(pool: Any, user_id: UUID, request_id: str, label_id: UUID,
                          payload: ResolveRequest, *, client: ShopifyAdminClient | None = None) -> dict[str, Any]:
    """The founder closes an unclear purchase after checking Shopify admin.

    "Not bought" unlocks Get label, so it is only accepted when Shopify itself
    shows no label: the purchase result is read by id (if the app has one) and
    the order's fulfilments are read for any live label on these cards. If
    Shopify has this parcel's label it is adopted as bought instead.
    """

    async with user_connection(pool, user_id, request_id) as connection:
        row = await _admin_label(connection, label_id)
    if row["status"] != "UNKNOWN":
        raise HTTPException(409, "Only an unclear label purchase can be resolved here.")
    if payload.outcome == "BOUGHT":
        async with user_connection(pool, user_id, request_id) as connection:
            row = await _admin_label(connection, label_id)
            if row["status"] != "UNKNOWN":
                raise HTTPException(409, "Only an unclear label purchase can be resolved here.")
            await connection.execute(
                """update tcg.shipping_label_purchases
                   set status='PURCHASED',purchased_at=clock_timestamp(),
                       tracking_number=coalesce(tracking_number,$2),version=version+1,updated_at=now()
                   where id=$1 and status='UNKNOWN'""", label_id, payload.tracking_number)
        log.info("SHIPPING_LABEL_RESOLVED label_id=%s outcome=BOUGHT", label_id)
        return {"state": "PURCHASED"}

    try:
        client = client or _client()
        line_gids = await _line_gids(pool, user_id, request_id, row)
        poll = (await poll_shopify_label_result(client, row["shopify_result_gid"])
                if row["shopify_result_gid"] else None)
        data = await client.graphql(query=LABEL_FULFILMENTS_QUERY,
                                    variables={"id": canonical_shopify_order_gid(row["shopify_order_id"])})
        decision, found = not_bought_decision(poll, data.get("order"), line_gids,
                                              since=row["reserved_at"] - timedelta(seconds=30))
    except (LabelRefused, ShopifyApiError, ValueError) as exc:
        log.warning("SHIPPING_LABEL_NOT_BOUGHT_CHECK_FAILED label_id=%s type=%s", label_id, type(exc).__name__)
        raise HTTPException(503, "Shopify could not be checked, so nothing was changed. Try again shortly.") from exc
    log.info("SHIPPING_LABEL_NOT_BOUGHT_CHECK label_id=%s decision=%s", label_id, decision)
    if decision == "ADOPT":
        after = await _record_purchased(pool, user_id, True, request_id, row, found or {})
        return {"state": after["status"], "adopted_from_shopify": True}
    if decision == "WAIT":
        raise HTTPException(409, "Shopify is still making this label. Nothing was changed. Check again shortly.")
    if decision == "CHECK_BY_HAND":
        raise HTTPException(409, "Shopify shows a live label on these cards that the app cannot match to this "
                                 "purchase. Nothing was changed. Check the order in Shopify admin.")
    async with user_connection(pool, user_id, request_id) as connection:
        row = await _admin_label(connection, label_id)
        if row["status"] != "UNKNOWN":
            raise HTTPException(409, "Only an unclear label purchase can be resolved here.")
        await connection.execute(
            """update tcg.shipping_label_purchases
               set status='FAILED',failed_at=clock_timestamp(),failure_code='FOUNDER_CONFIRMED_NOT_BOUGHT',
                   version=version+1,updated_at=now() where id=$1 and status='UNKNOWN'""", label_id)
    log.info("SHIPPING_LABEL_RESOLVED label_id=%s outcome=NOT_BOUGHT", label_id)
    return {"state": "FAILED", "adopted_from_shopify": False}


@admin_router.post("/{label_id}/cost")
async def record_label_cost_route(label_id: UUID, payload: CostRequest, request: Request,
                                  user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    return await record_label_cost(request.app.state.db_pool, user.user_id, request.state.request_id,
                                   label_id, payload)


@admin_router.post("/{label_id}/void")
async def void_label_route(label_id: UUID, payload: VoidRequest, request: Request,
                           user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    return await void_label(request.app.state.db_pool, user.user_id, request.state.request_id, label_id, payload)


@admin_router.post("/{label_id}/resolve")
async def resolve_unknown_route(label_id: UUID, payload: ResolveRequest, request: Request,
                                user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    return await resolve_unknown(request.app.state.db_pool, user.user_id, request.state.request_id,
                                 label_id, payload)


# ---------------------------------------------------------------------------
# Background: finish purchases nobody is watching (reads Shopify; never buys)
# ---------------------------------------------------------------------------
async def resolve_open_labels(pool: Any, actor_user_id: UUID, request_id: str, *, limit: int = 25,
                              client: ShopifyAdminClient | None = None) -> dict[str, int]:
    counts = {"open": 0, "resolved": 0}
    if not labels_enabled():
        return counts
    async with user_connection(pool, actor_user_id, request_id) as connection:
        await require_platform_admin(connection)
        rows = await connection.fetch(
            f"""select {LABEL_COLUMNS} from tcg.shipping_label_purchases
                where status in ('RESERVED','SUBMITTED','UNKNOWN') order by reserved_at limit $1""", limit)
    for row in rows:
        counts["open"] += 1
        after = await _advance(pool, actor_user_id, True, request_id, dict(row), client)
        counts["resolved"] += int(after["status"] in ("PURCHASED", "FAILED"))
    return counts
