"""Founder alerts when a sale on one channel could not be mirrored on another.

A card must never stay for sale on a second channel without anyone knowing.
The webhook that failed is retried by the channel that sent it; this raises an
Action Required item (category CHANNEL) for the founder as well, so a failure
that retries cannot fix is seen by a person. When the retry does succeed the
alert is closed again.

Best effort and never raises: an alert must not mask or change the original
failure. Runs as the configured system admin (the same actor the Shopify order
webhooks and the funds release use).
"""
from __future__ import annotations

import json
import logging
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from .action_required import resolve_action_required, upsert_action_required
from .db import user_connection
from .settings import get_settings

log = logging.getLogger(__name__)

EBAY_ORDER_CONFLICT = "EBAY_ORDER_CONFLICT"
EBAY_SALE_SHOPIFY_NOT_UPDATED = "EBAY_SALE_SHOPIFY_NOT_UPDATED"
EBAY_ORDER_NOT_RECORDED = "EBAY_ORDER_NOT_RECORDED"
# Something on an eBay order has no Drop Rate listing behind it (listed on eBay
# by hand). The order's Drop Rate cards are recorded as normal.
EBAY_UNMANAGED_ORDER_LINES = "EBAY_UNMANAGED_ORDER_LINES"
SHOPIFY_SALE_EBAY_NOT_UPDATED = "SHOPIFY_SALE_EBAY_NOT_UPDATED"
# eBay fee pass (ebay_fees.py).
EBAY_FEE_NOT_RECORDED = "EBAY_FEE_NOT_RECORDED"
EBAY_FEE_CHANGED_AFTER_RELEASE = "EBAY_FEE_CHANGED_AFTER_RELEASE"
EBAY_FEE_REVERSED_IN_FULL = "EBAY_FEE_REVERSED_IN_FULL"
EBAY_FEE_PARTIAL_REFUND = "EBAY_FEE_PARTIAL_REFUND"
EBAY_REFUND_NOT_RECORDED = "EBAY_REFUND_NOT_RECORDED"
# eBay refund import (ebay_refunds.py): a refund eBay shows that cannot be put
# against a card automatically. While open, the order's money is not released
# and the sellers on it are not paid out.
EBAY_REFUND_NEEDS_REVIEW = "EBAY_REFUND_NEEDS_REVIEW"
# Open alerts that hold an order's 7-day release (funds_release) and the
# automatic payout of every owner with a card on the order (auto_payouts).
EBAY_REFUND_HOLD_CODES = (EBAY_REFUND_NOT_RECORDED, EBAY_REFUND_NEEDS_REVIEW)
# Whatnot channel (whatnot_sales.py, whatnot_fees.py).
WHATNOT_ORDER_CONFLICT = "WHATNOT_ORDER_CONFLICT"
WHATNOT_ORDER_NOT_RECORDED = "WHATNOT_ORDER_NOT_RECORDED"
WHATNOT_SALE_SHOPIFY_NOT_UPDATED = "WHATNOT_SALE_SHOPIFY_NOT_UPDATED"
WHATNOT_SALE_EBAY_NOT_UPDATED = "WHATNOT_SALE_EBAY_NOT_UPDATED"
SALE_WHATNOT_NOT_UPDATED = "SALE_WHATNOT_NOT_UPDATED"
WHATNOT_FEE_NOT_RECORDED = "WHATNOT_FEE_NOT_RECORDED"
# Whatnot cancelled or failed an order Drop Rate had recorded as a sale. While
# open, the order's money is not released and its sellers are not paid out
# (the alert's metadata carries the Drop Rate order id, as the eBay holds do).
WHATNOT_ORDER_CANCELLED = "WHATNOT_ORDER_CANCELLED_AFTER_SALE"
WHATNOT_HOLD_CODES = (WHATNOT_ORDER_CANCELLED,)
# Shopify product could not be offered on Whatnot's Shopify sales channel
# (shopify_whatnot_channel.py). The Shopify listing itself is unaffected.
WHATNOT_PUBLICATION_FAILED = "WHATNOT_PUBLICATION_FAILED"
# A Shopify order created by an app that is neither the Online Store nor a
# known sales channel (whatnot_shopify_channel.origin_hold_code). While open,
# the Shopify fee import skips the order and its 7-day release waits, so its
# money never becomes available to pay out. Closed by the founder after checking the order, or
# automatically when the app is added as a Whatnot identifier.
SHOPIFY_ORDER_ORIGIN_UNKNOWN = "SHOPIFY_ORDER_ORIGIN_UNKNOWN"
# A Shopify order created by a test or tooling app (or marked test by Shopify):
# never treated as a real sale until a founder says so.
SHOPIFY_TEST_ORDER = "SHOPIFY_TEST_ORDER"
ORIGIN_HOLD_CODES = (SHOPIFY_ORDER_ORIGIN_UNKNOWN, SHOPIFY_TEST_ORDER)
# Every open alert code that holds an order's release and its sellers' payouts.
ORDER_HOLD_CODES = EBAY_REFUND_HOLD_CODES + WHATNOT_HOLD_CODES + ORIGIN_HOLD_CODES
# A slab added by one account whose certificate is in another account's active
# stock (slab_certificate_alerts.py). Duplicates are allowed (owner, 5 Dec 2026);
# the founders are told, the seller is not stopped.
CERTIFICATE_ALSO_IN_OTHER_ACCOUNT = "CERTIFICATE_ALSO_IN_OTHER_ACCOUNT"
# Read-only checks on sold cards (sale_alerts.py, 8 Dec 2026). Shown only: they hold nothing, so
# they are deliberately not in ORDER_HOLD_CODES.
SALE_NOT_POSTED = "SALE_NOT_POSTED"
PAID_ORDER_CANCELLED_NOT_REFUNDED = "PAID_ORDER_CANCELLED_NOT_REFUNDED"

_ALERTS: dict[str, tuple[str, str, str, str]] = {
    SALE_NOT_POSTED: (
        "HIGH",
        "Sold over a week ago, not marked posted: {reference}",
        "This card was sold and paid for more than 7 days ago, but nobody has marked it posted. The buyer may "
        "still be waiting, and the seller's money for it cannot be released until it is posted and delivered. "
        "Nothing was changed.",
        "Check whether it was sent. If it was, mark it posted (with tracking) on the founders' fulfilment page; "
        "if not, post it or refund the buyer. This alert closes by itself once it is marked posted.",
    ),
    PAID_ORDER_CANCELLED_NOT_REFUNDED: (
        "HIGH",
        "Order cancelled after payment, no refund recorded: {reference}",
        "The order was cancelled after the buyer paid, but no refund has been recorded and the card is still "
        "marked sold, so it is off sale and the sale is still in the seller's balance. Nothing was changed.",
        "Check the order in the channel's admin. If the buyer was refunded, record the refund (restocking the "
        "card if it is coming back); if the cancel was a mistake, resolve this item.",
    ),
    CERTIFICATE_ALSO_IN_OTHER_ACCOUNT: (
        "MEDIUM",
        "Slab {reference}",
        "A seller added a slab whose grader and certificate are already in another account's active stock. "
        "Nothing was refused: duplicates are allowed. One certificate is one physical slab, so one of the two "
        "items may be a mistake or a sale between sellers not yet recorded.",
        "Compare the two items (their inventory codes are in the title). Withdraw the one that should not be "
        "for sale, or resolve this item if both are right.",
    ),
    SHOPIFY_ORDER_ORIGIN_UNKNOWN: (
        "HIGH",
        "Shopify order {reference} came from an app Drop Rate does not know",
        "The order was not placed on the Drop Rate shop and not by a known sales channel. The card is marked "
        "sold, so it cannot sell twice, but the seller's money for it is held until you check the order.",
        "Open the order in Shopify admin and see which app created it. If it is a Whatnot sale, add the app with "
        "the Whatnot identifier route; if it is an ordinary sale, resolve this item; if it should not exist, "
        "cancel the order in Shopify with restock.",
    ),
    SHOPIFY_TEST_ORDER: (
        "HIGH",
        "Shopify order {reference} is a test order",
        "The order was created by a test or tooling app (or Shopify marked it as a test). The card is marked "
        "sold so it cannot sell twice, but the order is not treated as a real sale: the seller's money for it "
        "is held.",
        "Cancel the order in Shopify admin with restock: the card goes back on sale and its money is reversed. "
        "Resolve this item instead only if it really was a customer's sale.",
    ),
    WHATNOT_PUBLICATION_FAILED: (
        "MEDIUM",
        "Shopify product {reference} is not on the Whatnot channel",
        "The card is listed on the Drop Rate shop, but it could not be added to Whatnot's Shopify sales channel, "
        "so it will not appear on Whatnot. The shop listing was not changed.",
        "Run the Whatnot channel report in Founder HQ and add the missing products, or add this product to the "
        "Whatnot channel in Shopify admin.",
    ),
    EBAY_ORDER_CONFLICT: (
        "CRITICAL",
        "eBay order {reference}: the card was already sold or held elsewhere",
        "A buyer paid on eBay for a card that Drop Rate had already sold or reserved on another channel. "
        "No sale was recorded for the eBay order.",
        "Open the order on eBay: cancel and refund it, or send another copy if one exists.",
    ),
    EBAY_SALE_SHOPIFY_NOT_UPDATED: (
        "HIGH",
        "eBay order {reference}: Shopify stock could not be updated",
        "The eBay sale is recorded and the card is marked sold, but Shopify could not be set to zero. "
        "The card may still show for sale on Shopify until eBay sends the notification again.",
        "Check the product in Shopify admin and set its stock to zero if it is still for sale.",
    ),
    EBAY_ORDER_NOT_RECORDED: (
        "HIGH",
        "eBay order {reference} could not be recorded",
        "Drop Rate could not record this eBay order (it may contain a listing Drop Rate does not manage).",
        "Open the order on eBay and check which card sold.",
    ),
    EBAY_UNMANAGED_ORDER_LINES: (
        "MEDIUM",
        "eBay order {reference}: includes items Drop Rate does not manage",
        "A buyer paid for something with no Drop Rate listing behind it (listed on eBay by hand). No owner was "
        "credited for it and no Drop Rate stock changed. Any Drop Rate cards on the same order were recorded "
        "as sold.",
        "Open the order on eBay and post these items with the rest of the order. If the same item is also for "
        "sale anywhere else, take it down there.",
    ),
    SHOPIFY_SALE_EBAY_NOT_UPDATED: (
        "HIGH",
        "Shopify order {reference}: the eBay listing could not be updated",
        "The Shopify order is recorded, but the matching eBay listing could not be ended or put back. "
        "Until Shopify sends the update again the eBay listing may be wrong.",
        "Check the listing on eBay: end it if the card is sold or held, relist it if the order was cancelled.",
    ),
    EBAY_FEE_NOT_RECORDED: (
        "HIGH",
        "eBay order {reference}: the eBay fee could not be recorded",
        "The hourly fee check tried this order several times and stopped. Until a fee is confirmed the "
        "seller's money for it is not released.",
        "Open the order on eBay. Enter the fee with the manual eBay fee route, or record the refund or "
        "cancellation if there was one.",
    ),
    EBAY_FEE_CHANGED_AFTER_RELEASE: (
        "HIGH",
        "eBay order {reference}: eBay changed its fee after the money was released",
        "eBay now shows a different fee for this order than Drop Rate recorded, and the seller's money for "
        "it has already been released. Nothing was changed automatically.",
        "Compare the fee on eBay with the recorded fee and decide whether to adjust the seller's balance.",
    ),
    EBAY_FEE_REVERSED_IN_FULL: (
        "MEDIUM",
        "eBay order {reference}: the eBay fee was given back to the card's owner in full",
        "The sale was fully refunded or cancelled, so the recorded eBay fee was reversed. Drop Rate could not "
        "see how much of the fee eBay kept (eBay usually keeps part of it).",
        "Check the fee credit on eBay. If eBay kept part of the fee, decide whether to charge it to the owner.",
    ),
    EBAY_FEE_PARTIAL_REFUND: (
        "MEDIUM",
        "eBay order {reference}: part refund, eBay fee left unchanged",
        "Part of this eBay sale was refunded. eBay gives back part of its fee on a part refund, but Drop Rate "
        "does not guess how much; the recorded fee is unchanged.",
        "Check the fee credit on eBay and adjust the card owner's balance if needed.",
    ),
    EBAY_REFUND_NOT_RECORDED: (
        "CRITICAL",
        "eBay order {reference}: refunded or cancelled on eBay but not in Drop Rate",
        "eBay shows a refund or cancellation for this order, but Drop Rate still has it as a paid sale. "
        "The seller's money for it could be released.",
        "Record the refund in Drop Rate now.",
    ),
    EBAY_REFUND_NEEDS_REVIEW: (
        "CRITICAL",
        "eBay order {reference}: a refund needs to be put against the right card",
        "eBay shows a refund on this order that Drop Rate could not put against a card on its own (eBay did "
        "not say which card, the amount does not fit, or the refund is still being processed). Until this is "
        "closed the order's money is not released and the sellers on it are not paid out.",
        "Open the order on eBay, then record the refund against the right card with the eBay refund route. "
        "This closes by itself once eBay and Drop Rate agree.",
    ),
    WHATNOT_ORDER_CONFLICT: (
        "CRITICAL",
        "Whatnot order {reference}: the card was already sold or held elsewhere",
        "A buyer bought on Whatnot a card that Drop Rate had already sold, reserved or taken off sale on "
        "another channel. No sale was recorded for the Whatnot order.",
        "Open the order on Whatnot: cancel it, or send another copy if one exists.",
    ),
    WHATNOT_ORDER_NOT_RECORDED: (
        "HIGH",
        "Whatnot order {reference} could not be recorded",
        "Drop Rate could not record this Whatnot order (it may contain a product Drop Rate does not manage, "
        "more than one of a card, or a price that is not in pounds).",
        "Open the order on Whatnot and check which card sold.",
    ),
    WHATNOT_SALE_SHOPIFY_NOT_UPDATED: (
        "HIGH",
        "Whatnot order {reference}: Shopify stock could not be updated",
        "The Whatnot sale is recorded and the card is marked sold, but Shopify could not be set to zero. "
        "The card may still show for sale on Shopify until the next automatic retry.",
        "Check the product in Shopify admin and set its stock to zero if it is still for sale.",
    ),
    WHATNOT_SALE_EBAY_NOT_UPDATED: (
        "HIGH",
        "Whatnot order {reference}: the eBay listing could not be ended",
        "The Whatnot sale is recorded and the card is marked sold, but its eBay listing could not be ended. "
        "The card may still show for sale on eBay until the next automatic retry.",
        "Check the listing on eBay and end it if it is still live.",
    ),
    SALE_WHATNOT_NOT_UPDATED: (
        "HIGH",
        "Item {reference}: the Whatnot listing could not be updated",
        "A card was sold, held or taken off sale, but its Whatnot listing could not be set to zero "
        "(or put back after a cancelled order). The card may still show for sale on Whatnot.",
        "Check the product on Whatnot and set its quantity to zero if the card is no longer for sale. "
        "Drop Rate keeps trying and closes this once it has gone through.",
    ),
    WHATNOT_FEE_NOT_RECORDED: (
        "HIGH",
        "Whatnot order {reference}: the Whatnot fee could not be recorded",
        "Whatnot's financial report did not give a fee Drop Rate could use for this order. Until a fee is "
        "confirmed the seller's money for it is not released.",
        "Open the order's earnings on Whatnot and compare them with the recorded sale.",
    ),
    WHATNOT_ORDER_CANCELLED: (
        "CRITICAL",
        "Whatnot order {reference}: cancelled on Whatnot but still a sale in Drop Rate",
        "Whatnot shows this order as cancelled or failed after Drop Rate recorded it as a sale. Nothing was "
        "undone automatically. Until this is closed the order's money is not released and the sellers on it "
        "are not paid out.",
        "Check the order on Whatnot, then record the refund or cancellation in Drop Rate.",
    ),
}


def _dedupe_key(code: str, reference: str) -> str:
    return f"{code.lower()}:{reference}"


async def _admin_owner(connection: Any) -> UUID | None:
    return await connection.fetchval(
        """select owner_id from tcg.owner_memberships
           where user_id=tcg.current_user_id() and active and role='PLATFORM_ADMIN'
             and tcg.is_platform_admin()
           order by created_at limit 1""")


def _actor() -> UUID | None:
    actor = getattr(get_settings(), "catalogue_maintenance_actor_user_id", None)
    return UUID(str(actor)) if actor else None


async def raise_channel_alert(pool: Any, code: str, reference: str, *, metadata: dict[str, Any] | None = None,
                              extra_detail: str = "") -> bool:
    """Open (or refresh) the alert. Returns True if it was written."""

    try:
        severity, title, detail, action = _ALERTS[code]
        actor = _actor()
        if actor is None or not reference:
            log.error("CHANNEL_ALERT_NOT_RAISED code=%s reason=no_system_admin_or_reference", code)
            return False
        async with user_connection(pool, actor, f"channel-alert:{reference}") as connection:
            owner_id = await _admin_owner(connection)
            if owner_id is None:
                log.error("CHANNEL_ALERT_NOT_RAISED code=%s reason=actor_not_admin", code)
                return False
            await upsert_action_required(
                connection, owner_id=owner_id, category="CHANNEL", code=code, entity_type="ORDER",
                entity_id=uuid5(NAMESPACE_URL, f"channel-order:{code}:{reference}"),
                dedupe_key=_dedupe_key(code, reference), title=title.format(reference=reference),
                detail=f"{detail} {extra_detail}".strip(), recommended_action=action, severity=severity,
                metadata={"order_reference": reference, **(metadata or {})})
        return True
    except Exception as exc:  # noqa: BLE001 - alerting must never mask the original failure
        log.error("CHANNEL_ALERT_FAILED code=%s type=%s", code, type(exc).__name__)
        return False


async def clear_channel_alert(pool: Any, code: str, reference: str) -> None:
    """Close the alert once the same update has gone through. Never raises."""

    try:
        actor = _actor()
        if actor is None or not reference:
            return
        async with user_connection(pool, actor, f"channel-alert:{reference}") as connection:
            owner_id = await _admin_owner(connection)
            if owner_id is not None:
                await resolve_action_required(connection, owner_id=owner_id,
                                              dedupe_key=_dedupe_key(code, reference), actor_user_id=actor)
    except Exception as exc:  # noqa: BLE001
        log.error("CHANNEL_ALERT_CLEAR_FAILED code=%s type=%s", code, type(exc).__name__)


async def upsert_channel_alert_in_transaction(connection: Any, code: str, reference: str, *,
                                              metadata: dict[str, Any] | None = None) -> None:
    """Open (or refresh) the alert inside the caller's platform-admin transaction. Raises on failure.

    For alerts that hold money: the hold must be written together with the
    decision, so a failure undoes both instead of leaving money unheld.
    """

    severity, title, detail, action = _ALERTS[code]
    owner_id = await _admin_owner(connection)
    if owner_id is None:
        raise PermissionError("Channel alerts need a platform-admin actor")
    await upsert_action_required(
        connection, owner_id=owner_id, category="CHANNEL", code=code, entity_type="ORDER",
        entity_id=uuid5(NAMESPACE_URL, f"channel-order:{code}:{reference}"),
        dedupe_key=_dedupe_key(code, reference), title=title.format(reference=reference),
        detail=detail, recommended_action=action, severity=severity,
        metadata={"order_reference": reference, **(metadata or {})})


async def dismissed_channel_alert_metadata(connection: Any, code: str, reference: str) -> dict[str, Any] | None:
    """What the alert said when the founder dismissed it; None unless it is dismissed now."""

    owner_id = await _admin_owner(connection)
    if owner_id is None:
        raise PermissionError("Channel alerts need a platform-admin actor")
    metadata = await connection.fetchval(
        "select metadata from tcg.action_required_items where owner_id=$1 and dedupe_key=$2 and status='DISMISSED'",
        owner_id, _dedupe_key(code, reference))
    if isinstance(metadata, str):
        metadata = json.loads(metadata)
    return metadata if isinstance(metadata, dict) else None


async def resolve_channel_alert_in_transaction(connection: Any, code: str, reference: str,
                                               actor_user_id: UUID) -> bool:
    """Close the alert inside the caller's platform-admin transaction. True if one was open."""

    owner_id = await _admin_owner(connection)
    if owner_id is None:
        raise PermissionError("Channel alerts need a platform-admin actor")
    return await resolve_action_required(connection, owner_id=owner_id, dedupe_key=_dedupe_key(code, reference),
                                         actor_user_id=actor_user_id) is not None
