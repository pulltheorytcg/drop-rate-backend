"""Whatnot sales channel: publish, shared stock, order webhook and reconciliation.

Modelled on ``ebay_sales.py`` and switched OFF by default. See
docs/WHATNOT_CHANNEL.md for what Whatnot's documentation confirmed, the switch-on
order and what is not proven against the live API.

Rules kept from the eBay channel (CLAUDE.md sections 2, 8, 11):

* PostgreSQL is the source of truth. One physical item is one Whatnot product
  with one variant and quantity 1, linked by the exact inventory code (the SKU
  Shopify and eBay carry) in ``tcg.whatnot_inventory_links``.
* Every remote write is read back and verified; anything ambiguous fails closed.
* The owner of a sold card comes from that immutable link, never from a title.
* The database change commits first; calls to other channels follow, are
  idempotent, and a failure raises an Action Required item for the founder.
* ``TCG_WHATNOT_PUBLISH_ENABLED`` gates publishing; ``TCG_WHATNOT_SELLER_SYNC_ENABLED``
  gates every other call to Whatnot. With the sync switch off this module makes
  no outbound call at all.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import logging
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field

from .listing_names import LIBRARY_COLUMN, listing_view
from .access_control import require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .channel_alerts import (
    SALE_WHATNOT_NOT_UPDATED,
    WHATNOT_ORDER_CANCELLED,
    WHATNOT_ORDER_CONFLICT,
    WHATNOT_ORDER_NOT_RECORDED,
    WHATNOT_SALE_EBAY_NOT_UPDATED,
    WHATNOT_SALE_SHOPIFY_NOT_UPDATED,
    clear_channel_alert,
    raise_channel_alert,
)
from .db import user_connection
from .ebay_sell_client import EbaySellApiError
from .media_resolver import resolve_media
from .ownership import current_owner as _owner
from .settings import get_settings
from .shopify_client import ShopifyApiError
from .whatnot_client import (
    CONFLICT,
    INVALID_RESPONSE,
    NOT_CONFIGURED,
    WhatnotApiError,
    WhatnotClient,
    whatnot_id,
    whatnot_client,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/whatnot", tags=["whatnot-sales"])

MAX_WEBHOOK_BYTES = 512 * 1024
# https://developers.whatnot.com/getting-started/webhooks ("Verifying signatures"):
# reject a delivery whose webhook-timestamp is more than 5 minutes from our clock.
WEBHOOK_TOLERANCE_SECONDS = 5 * 60
WEBHOOK_SECRET_PREFIX = "wn_wh_"
ORDER_TOPICS = frozenset({"orders.created", "orders.updated"})
# Order.status (https://developers.whatnot.com/api-reference/tag/orders/get/orders/order_id):
# "`pending` orders aren't ready to fulfill; fulfill `pending_fulfillment` orders."
SOLD_STATUSES = frozenset({"pending_fulfillment", "completed"})
NOT_SOLD_STATUSES = frozenset({"cancelled", "failed"})
WAITING_STATUSES = frozenset({"pending"})
TITLE_MAX = 80
PRIOR_ATTEMPT_SCAN_PAGES = 40
EVENT_MAX_ATTEMPTS = 12
RECONCILE_LOOP_SECONDS = 300
RECONCILE_FIRST_DELAY_SECONDS = 120
RECONCILE_ORDER_PAGES = 2

# Whatnot product taxonomy v1.2.3, "Trading Card Games" branch
# (https://developers.whatnot.com/taxonomy ->
# https://github.com/Whatnot-Inc/product-taxonomy data/taxonomy.json, read 3 Dec 2026).
# None of these categories has a required attribute. A game not listed here is
# not published (fail closed) rather than put in a guessed category.
WHATNOT_CATEGORY_IDS = {
    "pokemon": "2", "pokémon": "2", "pokemon tcg": "2",
    "yu-gi-oh!": "8", "yu-gi-oh": "8",
    "magic: the gathering": "9",
    "dragon ball super": "12", "dragon ball super masters": "12", "dragon ball super fusion world": "12",
    "digimon": "94",
    "one piece": "567", "one piece card game": "567",
    "lorcana": "2013", "disney lorcana": "2013",
}


class WhatnotListRequest(BaseModel):
    version: int = Field(ge=1)


class WhatnotChannelConflict(RuntimeError):
    def __init__(self, link_id: UUID, status: str) -> None:
        super().__init__(f"Physical inventory is {status}; manual resolution is required")
        self.link_id = link_id
        self.status = status


# --- Gates ---------------------------------------------------------------

def _publish_missing(settings: Any) -> list[str]:
    """Names (never values) of everything still missing before a card can be published."""

    required = {
        "TCG_WHATNOT_API_TOKEN": getattr(settings, "whatnot_api_token", None),
        "TCG_WHATNOT_WEBHOOK_SECRET": getattr(settings, "whatnot_webhook_secret", None),
        "TCG_WHATNOT_DIMENSION_PROFILE_ID": getattr(settings, "whatnot_dimension_profile_id", None),
        # A card must never be listed where a sale elsewhere cannot take it down.
        "TCG_WHATNOT_SELLER_SYNC_ENABLED": getattr(settings, "whatnot_seller_sync_enabled", False),
        "TCG_WHATNOT_PUBLISH_ENABLED": getattr(settings, "whatnot_publish_enabled", False),
    }
    return [name for name, value in required.items() if not value]


def sync_enabled(settings: Any) -> bool:
    return bool(getattr(settings, "whatnot_seller_sync_enabled", False)
                and getattr(settings, "whatnot_api_token", None))


def channel_status(settings: Any) -> dict[str, Any]:
    """What the seller's channel list shows: NOT_CONNECTED, PUBLISHING_OFF or CONNECTED."""

    connected = bool(getattr(settings, "whatnot_api_token", None)
                     and getattr(settings, "whatnot_webhook_secret", None))
    publishing = connected and not _publish_missing(settings)
    return {
        "connected": connected,
        "sync_enabled": publishing,
        "connection_status": "CONNECTED" if publishing else "PUBLISHING_OFF" if connected else "NOT_CONNECTED",
    }


def _client(settings: Any) -> WhatnotClient:
    return whatnot_client(settings)


# --- Listing content ------------------------------------------------------

def _clean(value: object) -> str:
    return " ".join(str(value or "").split())


def whatnot_listing_price(store_price_minor: int, settings: Any) -> int:
    """Store Price plus the optional markup; the same formula as tcg.whatnot_listing_price."""

    if store_price_minor < 100:
        raise ValueError("Store Price must be at least £1")
    markup = int(getattr(settings, "whatnot_price_markup_bps", 0) or 0)
    return max(100, (store_price_minor * (10_000 + markup) + 5_000) // 10_000)


def _money(minor: int) -> dict[str, str]:
    # Money {amount: "Decimal amount in major currency units, e.g. 42.00", currency: ISO 4217}
    # https://developers.whatnot.com/api-reference/tag/products/patch/products/product_id/variants
    return {"amount": f"{Decimal(minor) / Decimal(100):.2f}", "currency": "GBP"}


def money_minor(value: object) -> int:
    """Pence from a Whatnot Money object; raises ValueError unless it is a clean GBP amount."""

    if not isinstance(value, dict) or str(value.get("currency") or "").upper() != "GBP":
        raise ValueError("Whatnot amount is not in pounds")
    try:
        amount = Decimal(str(value.get("amount")))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError("Whatnot amount is not a number") from exc
    minor = amount * 100
    if not amount.is_finite() or minor != minor.to_integral_value():
        raise ValueError("Whatnot amount is not a whole number of pence")
    return int(minor)


def _category_id(item: dict[str, Any]) -> str | None:
    return WHATNOT_CATEGORY_IDS.get(_clean(item.get("game")).casefold())


def _title(item: dict[str, Any]) -> str:
    parts = [_clean(item.get("name")), _clean(item.get("card_number")), _clean(item.get("set_name")),
             _clean(item.get("variant")), _clean(item.get("language")), _clean(item.get("condition"))]
    title = ""
    for part in parts:
        candidate = f"{title} {part}".strip() if part else title
        if len(candidate) > TITLE_MAX:
            break
        title = candidate
    return title or _clean(item.get("name"))[:TITLE_MAX]


def _description(item: dict[str, Any]) -> str:
    lines = [
        _clean(item.get("name")),
        *(f"{label}: {_clean(item.get(key))}" for label, key in (
            ("Game", "game"), ("Set", "set_name"), ("Card number", "card_number"), ("Version", "variant"),
            ("Rarity", "rarity"), ("Language", "language"), ("Condition", "condition")) if _clean(item.get(key))),
        "The picture is a stock image of this exact card. You will receive the card described, "
        "sent from the UK by Drop Rate.",
        f"Drop Rate item {item['inventory_code']}.",
    ]
    return "\n".join(line for line in lines if line)


def _product_payload(item: dict[str, Any], *, image_urls: list[str], settings: Any) -> dict[str, Any]:
    """CreateProductRequest / UpdateProductRequest body.
    https://developers.whatnot.com/api-reference/tag/products/post/products
    """
    item = dict(listing_view(item))  # English card and set names (15 Dec 2026)

    return {
        "title": _title(item),
        "description": _description(item),
        "external_id": item["inventory_code"],
        "category": {"id": _category_id(item)},
        "dimension_profile": {"id": str(settings.whatnot_dimension_profile_id)},
        "media": [{"url": url} for url in image_urls],
    }


async def _stock_image(connection: Any, item: dict[str, Any]) -> dict[str, Any]:
    """The approved stock (catalogue) picture for this exact printing. Never a scan or copy photo."""

    rows = await connection.fetch(
        """
        select * from tcg.media_assets
        where media_kind='IMAGE' and side='FRONT' and scope='CANONICAL_CARD' and catalogue_id=$1
        order by created_at, id
        """,
        item["catalogue_id"],
    )
    return resolve_media(item, [dict(row) for row in rows], channel="WHATNOT", purpose="LISTING",
                         whatnot_connected=True)


# --- Publish ---------------------------------------------------------------

async def _plan(pool: Any, user_id: UUID, request_id: str, inventory_id: UUID, expected_version: int,
                settings: Any) -> dict[str, Any]:
    async with user_connection(pool, user_id, request_id) as connection:
        owner = await _owner(connection)
        found = await connection.fetchrow(
            """
            select i.id, i.inventory_code, i.owner_id, i.catalogue_id, i.condition, i.grading_company, i.grade,
                   i.language, i.store_price_minor, i.identity_confirmed, i.status, i.sale_intent, i.version,
                   i.storage_location_id, i.condition_review_status,
                   p.product_type, p.game, p.name, p.set_name, p.card_number, p.variant, p.rarity,
                   """ + LIBRARY_COLUMN + """
            from tcg.inventory_items i
            join tcg.catalogue_products p on p.id = i.catalogue_id
            where i.id = $1 and i.owner_id = $2
            for update of i
            """,
            inventory_id, owner["id"],
        )
        if found is None:
            # Also the answer for another owner's item: nothing about it is revealed.
            raise HTTPException(status_code=404, detail="Inventory item not found")
        item = dict(found)
        if item["version"] != expected_version:
            raise HTTPException(status_code=409, detail="Inventory changed; refresh and try again")
        blockers: list[str] = []
        if item["product_type"] != "CARD":
            blockers.append("Whatnot v1 supports individual cards only")
        if item["status"] != "APPROVED":
            blockers.append("inventory must be APPROVED")
        if item["sale_intent"] != "FOR_SALE":
            blockers.append("inventory is in PERSONAL_COLLECTION")
        if not item["identity_confirmed"]:
            blockers.append("identity must be confirmed")
        if not item["language"]:
            blockers.append("language is required")
        if item["store_price_minor"] is None:
            blockers.append("Store Price is required")
        if item["storage_location_id"] is None:
            blockers.append("registered storage location is required")
        if item["grade"] or item["grading_company"]:
            # Graded slabs are sold on their own photographs (CLAUDE.md section 10);
            # this channel sends stock pictures only, so slabs are not listed here.
            blockers.append("Whatnot v1 lists raw cards only")
        elif item["condition"] != "Near Mint":
            blockers.append("raw-card Whatnot v1 requires Near Mint")
        if _category_id(item) is None:
            blockers.append("this game has no Whatnot category yet")
        media = await _stock_image(connection, item)
        blockers.extend(media["blockers"])
        if blockers:
            raise HTTPException(status_code=409, detail={"blockers": list(dict.fromkeys(blockers))})

        price_minor = whatnot_listing_price(int(item["store_price_minor"]), settings)
        existing = await connection.fetchrow(
            "select * from tcg.whatnot_inventory_links where inventory_id=$1 for update", inventory_id)
        if existing and existing["state"] == "SOLD":
            raise HTTPException(status_code=409, detail="Whatnot link is already sold")
        if existing and existing["state"] == "LIVE":
            return {"already_live": True, "link": dict(existing)}
        link = await connection.fetchrow(
            """
            insert into tcg.whatnot_inventory_links(
                inventory_id, owner_id, created_by_user_id, sku, state, listed_price_minor, currency,
                markup_bps, inventory_version_snapshot, last_error_code
            ) values ($1,$2,$3,$4,'PUBLISHING',$5,'GBP',$6,$7,null)
            on conflict (inventory_id) do update
            set state='PUBLISHING',
                listed_price_minor=excluded.listed_price_minor,
                markup_bps=excluded.markup_bps,
                inventory_version_snapshot=excluded.inventory_version_snapshot,
                last_error_code=null,
                version=tcg.whatnot_inventory_links.version+1,
                updated_at=clock_timestamp()
            returning *
            """,
            inventory_id, owner["id"], user_id, item["inventory_code"], price_minor,
            int(getattr(settings, "whatnot_price_markup_bps", 0) or 0), item["version"],
        )
        return {"already_live": False, "link": dict(link), "item": item, "price_minor": price_minor,
                "image_urls": media["imageUrls"],
                # An earlier attempt may have created a product whose id was never saved.
                "prior_attempt": existing is not None and existing["whatnot_product_id"] is None}


async def _mark_link_error(pool: Any, link_id: UUID, code: str) -> None:
    async with pool.acquire() as connection:
        version = await connection.fetchval("select version from tcg.whatnot_inventory_links where id=$1", link_id)
        if version is not None:
            await connection.fetchval(
                "select tcg.record_whatnot_channel_result($1,$2,'ERROR',null,$3)", link_id, version, code[:120])


async def _save_remote_ids(pool: Any, user_id: UUID, request_id: str, link_id: UUID, product_id: str,
                           variant_id: str | None) -> None:
    """Keep Whatnot's ids on the link as soon as they are known, so a retry never creates a second product."""

    async with user_connection(pool, user_id, request_id) as connection:
        saved = await connection.fetchval(
            """
            update tcg.whatnot_inventory_links
            set whatnot_product_id=coalesce(whatnot_product_id,$2),
                whatnot_variant_id=coalesce(whatnot_variant_id,$3), updated_at=clock_timestamp()
            where id=$1 and state='PUBLISHING'
            returning (whatnot_product_id=$2 and ($3::text is null or whatnot_variant_id=$3))
            """,
            link_id, product_id, variant_id)
    if saved is not True:
        raise WhatnotApiError(CONFLICT, detail="The Whatnot product could not be saved against this item")


async def _find_prior_product(client: WhatnotClient, sku: str) -> str | None:
    """A product an interrupted earlier attempt may have created for this exact inventory code."""

    products, complete = await client.list_products(max_pages=PRIOR_ATTEMPT_SCAN_PAGES)
    matches = [product for product in products if str(product.get("external_id") or "") == sku]
    if len(matches) > 1:
        raise WhatnotApiError(CONFLICT, detail="More than one Whatnot product carries this Drop Rate item code")
    if matches:
        return whatnot_id(matches[0].get("id"), "product id")
    if not complete:
        raise WhatnotApiError(
            CONFLICT, detail="An earlier Whatnot attempt for this item could not be ruled out; check Whatnot")
    return None


async def _single_variant(client: WhatnotClient, product_id: str) -> dict[str, Any]:
    variants = await client.list_variants(product_id)
    if len(variants) != 1:
        raise WhatnotApiError(INVALID_RESPONSE, detail="Whatnot product does not have exactly one variant")
    return variants[0]


async def _verify_listing(client: WhatnotClient, product_id: str, *, sku: str, price_minor: int | None,
                          quantity: int) -> dict[str, Any]:
    """Read the listing back from Whatnot and compare every fact Drop Rate relies on."""

    product = await client.get_product(product_id)
    if str(product.get("external_id") or "") != sku:
        raise WhatnotApiError(INVALID_RESPONSE, detail="Whatnot product does not carry this Drop Rate item code")
    variant = await _single_variant(client, product_id)
    inventory = variant.get("inventory")
    available = inventory.get("available_quantity") if isinstance(inventory, dict) else None
    if not isinstance(available, int) or isinstance(available, bool) or available != quantity:
        raise WhatnotApiError(INVALID_RESPONSE, detail="Whatnot quantity does not match what Drop Rate set")
    if price_minor is not None:
        try:
            listed = money_minor(variant.get("price"))
        except ValueError:
            listed = None
        if str(variant.get("sku") or "") != sku or listed != price_minor:
            raise WhatnotApiError(INVALID_RESPONSE, detail="Whatnot price or SKU does not match what Drop Rate set")
    return variant


async def _take_down(client: WhatnotClient, link: dict[str, Any], key: str) -> None:
    """Set the Whatnot quantity to zero and read it back (idempotent)."""

    await client.set_inventory(str(link["whatnot_variant_id"]), 0, key)
    await _verify_listing(client, str(link["whatnot_product_id"]), sku=str(link["sku"]),
                          price_minor=None, quantity=0)


async def publish_inventory_to_whatnot(pool: Any, *, inventory_id: UUID, expected_version: int,
                                       user_id: UUID, request_id: str) -> dict[str, Any]:
    """Publish one approved, for-sale card as one Whatnot product with quantity 1."""

    settings = get_settings()
    missing = _publish_missing(settings)
    if missing:
        # Checked before anything is read, written or sent.
        raise HTTPException(status_code=409, detail={
            "message": "Whatnot publishing is not switched on", "missing": missing})
    if pool.get_max_size() < 2:
        raise HTTPException(503, "Whatnot publishing requires a database pool of at least two connections")
    async with pool.acquire() as lock_connection:
        key = f"whatnot-publish:{inventory_id}"
        if not await lock_connection.fetchval("select pg_try_advisory_lock(hashtextextended($1,0))", key):
            raise HTTPException(409, "Whatnot sync is already in progress; refresh shortly")
        try:
            return await _publish(pool, settings, inventory_id, expected_version, user_id, request_id)
        finally:
            await lock_connection.fetchval("select pg_advisory_unlock(hashtextextended($1,0))", key)


async def _publish(pool: Any, settings: Any, inventory_id: UUID, expected_version: int, user_id: UUID,
                   request_id: str) -> dict[str, Any]:
    plan = await _plan(pool, user_id, request_id, inventory_id, expected_version, settings)
    if plan["already_live"]:
        return jsonable_encoder({"status": "LIVE", **plan["link"], "idempotent": True})
    link, item, price_minor = plan["link"], plan["item"], plan["price_minor"]
    link_id, sku = link["id"], item["inventory_code"]
    product_id = link.get("whatnot_product_id")
    variant_id = link.get("whatnot_variant_id")
    stocked = False

    async def undo() -> None:
        """Take a half-finished listing off sale again; a failure here is flagged, never hidden."""

        if not (stocked and product_id and variant_id):
            return
        try:
            await _take_down(client, {"whatnot_product_id": product_id, "whatnot_variant_id": variant_id,
                                      "sku": sku}, f"dr-undo:{link_id}:v{link['version']}")
        except WhatnotApiError:
            logger.error("WHATNOT_PUBLISH_UNDO_FAILED link_id=%s", link_id)
            await raise_channel_alert(pool, SALE_WHATNOT_NOT_UPDATED, sku, metadata={"reason": "PUBLISH_UNDO"})

    try:
        client = _client(settings)
        payload = _product_payload(item, image_urls=plan["image_urls"], settings=settings)
        if not product_id and plan["prior_attempt"]:
            product_id = await _find_prior_product(client, sku)
        if product_id:
            current = await client.get_product(product_id)
            if str(current.get("external_id") or "") != sku:
                raise WhatnotApiError(CONFLICT, detail="Whatnot product does not carry this Drop Rate item code")
            await client.update_product(product_id, payload)
        else:
            product_id = whatnot_id((await client.create_product(payload)).get("id"), "product id")
        await _save_remote_ids(pool, user_id, request_id, link_id, product_id, None)
        variant = await _single_variant(client, product_id)
        if variant_id and str(variant["id"]) != str(variant_id):
            raise WhatnotApiError(CONFLICT, detail="Whatnot variant changed since the last attempt")
        variant_id = str(variant["id"])
        await _save_remote_ids(pool, user_id, request_id, link_id, product_id, variant_id)
        await client.update_variant(product_id, {"id": variant_id, "sku": sku, "external_id": sku,
                                                 "price": _money(price_minor)})
        await client.set_inventory(variant_id, 1, f"dr-publish:{link_id}:v{link['version']}")
        stocked = True
        await client.sell_on_profile_shop(product_id)
        await _verify_listing(client, product_id, sku=sku, price_minor=price_minor, quantity=1)
        merchandising = await client.get_merchandising(product_id)
        if merchandising.get("transaction_type") != "buy_it_now" or merchandising.get("reserved_for_live") is not False:
            raise WhatnotApiError(INVALID_RESPONSE, detail="Whatnot listing could not be verified as on sale")
    except (WhatnotApiError, ValueError) as exc:
        reason = getattr(exc, "reason", "INVALID_LISTING")
        await undo()
        await _mark_link_error(pool, link_id, f"PUBLISH:{reason}")
        logger.warning("WHATNOT_PUBLISH_FAILED link_id=%s reason=%s status=%s type=%s", link_id, reason,
                       getattr(exc, "status_code", None), getattr(exc, "problem_type", None))
        raise HTTPException(
            status_code=502 if getattr(exc, "retryable", False) else 409,
            detail={"reason": reason, "message": getattr(exc, "detail", str(exc))},
        ) from exc

    stale = False
    try:
        async with user_connection(pool, user_id, request_id) as connection:
            owner = await _owner(connection)
            current = await connection.fetchrow(
                "select status, sale_intent, version from tcg.inventory_items where id=$1 and owner_id=$2 for update",
                inventory_id, owner["id"])
            if (current is None or current["status"] != "APPROVED" or current["sale_intent"] != "FOR_SALE"
                    or current["version"] != link["inventory_version_snapshot"]):
                stale = True
            else:
                saved = await connection.fetchrow(
                    """
                    update tcg.whatnot_inventory_links
                    set state='LIVE', last_synced_quantity=1,
                        published_at=coalesce(published_at,clock_timestamp()),
                        last_verified_at=clock_timestamp(), last_error_code=null, withdrawal_reason=null,
                        withdrawn_at=null, version=version+1, updated_at=clock_timestamp()
                    where id=$1 and owner_id=$2 and state='PUBLISHING'
                    returning *
                    """,
                    link_id, owner["id"])
                stale = saved is None
    except Exception:
        # The listing is live on Whatnot but Drop Rate could not record it: take it down.
        await undo()
        await _mark_link_error(pool, link_id, "PUBLISH:NOT_RECORDED")
        raise
    if stale:
        await undo()
        await _mark_link_error(pool, link_id, "INVENTORY_CHANGED_DURING_PUBLISH")
        raise HTTPException(
            status_code=409,
            detail="Inventory changed while Whatnot was publishing; the listing was taken down or flagged")
    return jsonable_encoder({"status": "LIVE", **dict(saved), "idempotent": False})


# --- Shared stock: other channels -> Whatnot ----------------------------------

async def _links_for_inventory(pool: Any, inventory_ids: list[str], states: tuple[str, ...]) -> list[dict[str, Any]]:
    async with pool.acquire() as connection:
        rows = await connection.fetch(
            """
            select * from tcg.whatnot_inventory_links
            where inventory_id = any($1::uuid[]) and state = any($2::text[])
              and whatnot_product_id is not null and whatnot_variant_id is not null
            order by created_at
            """,
            inventory_ids, list(states))
    return [dict(row) for row in rows]


async def withdraw_whatnot_for_inventory(pool: Any, inventory_ids: list[str], *, reason: str) -> None:
    """Take these items off sale on Whatnot (quantity zero, read back). Idempotent.

    Makes no call and reads nothing while the sync switch is off. Every listing
    is tried; one that cannot be taken down is flagged on its link, the founder
    is alerted (by item code) and the first failure is raised at the end. The
    reconciliation pass tries flagged listings again and closes the alert.
    """

    settings = get_settings()
    if not inventory_ids or not sync_enabled(settings):
        return
    links = await _links_for_inventory(pool, inventory_ids, ("LIVE", "ERROR", "PUBLISHING"))
    failure: WhatnotApiError | None = None
    for link in links:
        try:
            await _take_down(_client(settings), link, f"dr-withdraw:{link['id']}:v{link['version']}")
            async with pool.acquire() as connection:
                recorded = await connection.fetchval(
                    "select tcg.record_whatnot_channel_result($1,$2,'WITHDRAWN',$3,null)",
                    link["id"], link["version"], reason)
            if not recorded:
                raise WhatnotApiError(CONFLICT, detail="Whatnot listing taken down but inventory changed; retry")
        except WhatnotApiError as exc:
            await _mark_link_error(pool, link["id"], f"CROSS_CHANNEL:{reason}")
            await raise_channel_alert(pool, SALE_WHATNOT_NOT_UPDATED, str(link["sku"]),
                                      metadata={"reason": reason, "cause": exc.reason})
            failure = failure or exc
        else:
            await clear_channel_alert(pool, SALE_WHATNOT_NOT_UPDATED, str(link["sku"]))
    if failure is not None:
        raise failure


async def restore_whatnot_after_shopify_release(pool: Any, inventory_ids: list[str]) -> None:
    """Put back a listing that was only held for a Shopify order that was then cancelled."""

    settings = get_settings()
    if not inventory_ids or not sync_enabled(settings):
        return
    for link in await _links_for_inventory(pool, inventory_ids, ("WITHDRAWN",)):
        if link.get("withdrawal_reason") != "SHOPIFY_RESERVED":
            continue
        async with pool.acquire() as connection:
            item = await connection.fetchrow(
                "select status, sale_intent, store_price_minor from tcg.inventory_items where id=$1",
                link["inventory_id"])
        if not item or item["status"] != "APPROVED" or item["sale_intent"] != "FOR_SALE":
            continue
        try:
            target = whatnot_listing_price(int(item["store_price_minor"]), settings)
        except (TypeError, ValueError):
            target = None
        if target != int(link["listed_price_minor"]):
            await _mark_link_error(pool, link["id"], "RESTORE_PRICE_CHANGED")
            continue
        client = _client(settings)
        try:
            await client.set_inventory(str(link["whatnot_variant_id"]), 1, f"dr-restore:{link['id']}:v{link['version']}")
            await _verify_listing(client, str(link["whatnot_product_id"]), sku=str(link["sku"]),
                                  price_minor=int(link["listed_price_minor"]), quantity=1)
            async with pool.acquire() as connection:
                recorded = await connection.fetchval(
                    "select tcg.record_whatnot_channel_result($1,$2,'LIVE',null,null)", link["id"], link["version"])
            if not recorded:
                await _take_down(client, link, f"dr-restore-undo:{link['id']}:v{link['version']}")
                raise WhatnotApiError(CONFLICT, detail="Inventory changed during Whatnot restoration; taken down")
        except WhatnotApiError as exc:
            await _mark_link_error(pool, link["id"], "RESTORE_AFTER_SHOPIFY_RELEASE")
            await raise_channel_alert(pool, SALE_WHATNOT_NOT_UPDATED, str(link["sku"]),
                                      metadata={"reason": "RESTORE_AFTER_SHOPIFY_RELEASE", "cause": exc.reason})
            raise
        await clear_channel_alert(pool, SALE_WHATNOT_NOT_UPDATED, str(link["sku"]))


async def sync_whatnot_after_shopify_result(pool: Any, result: dict[str, Any]) -> None:
    """The Whatnot half of ``ebay_sales.sync_ebay_after_shopify_result`` (same actions, same order)."""

    action = str(result.get("action") or "")
    inventory_ids = [str(item.get("inventory_id")) for item in (result.get("items") or [])
                     if isinstance(item, dict) and item.get("inventory_id")]
    if not inventory_ids:
        return
    if action in {"PENDING_ORDER_RESERVED", "PENDING_ORDER_ALREADY_RESERVED"}:
        await withdraw_whatnot_for_inventory(pool, inventory_ids, reason="SHOPIFY_RESERVED")
    elif action in {"PAID_ORDER_RECORDED", "ORDER_ALREADY_RECORDED", "ORDER_ALREADY_FINALIZED"}:
        await withdraw_whatnot_for_inventory(pool, inventory_ids, reason="SHOPIFY_SOLD")
    elif action == "PENDING_ORDER_RELEASED":
        await restore_whatnot_after_shopify_release(pool, inventory_ids)


async def withdraw_whatnot_after_sale_elsewhere(pool: Any, inventory_ids: list[str], *, reason: str) -> bool:
    """For callers whose own work is already committed and must not fail: never raises.

    A failed take-down has already been flagged and alerted by
    ``withdraw_whatnot_for_inventory``; the reconciliation pass retries it.
    """

    try:
        await withdraw_whatnot_for_inventory(pool, inventory_ids, reason=reason)
    except (WhatnotApiError, asyncpg.PostgresError) as exc:
        logger.warning("WHATNOT_NOT_UPDATED reason=%s cause=%s", reason, getattr(exc, "reason", type(exc).__name__))
        return False
    return True


async def withdraw_whatnot_listings_no_longer_for_sale(pool: Any, *, limit: int = 25) -> dict[str, int]:
    """Safety net: take down every Whatnot listing whose card is no longer for sale.

    Catches what a hook missed or could not finish (Whatnot was down when the card
    sold elsewhere, or the card left sale by a route with no Whatnot hook).
    """

    counts = {"stock_checked": 0, "stock_withdrawn": 0, "stock_failed": 0}
    if not sync_enabled(get_settings()):
        return counts
    async with pool.acquire() as connection:
        rows = await connection.fetch("select * from tcg.whatnot_links_needing_withdrawal($1)", limit)
    counts["stock_checked"] = len(rows)
    for row in rows:
        done = await withdraw_whatnot_after_sale_elsewhere(pool, [str(row["inventory_id"])], reason=row["reason"])
        counts["stock_withdrawn" if done else "stock_failed"] += 1
    return counts


# --- Webhook signature -------------------------------------------------------

def verify_whatnot_signature(raw_body: bytes, *, webhook_id: str | None, timestamp: str | None,
                             signature_header: str | None, secret: str | None,
                             now: float | None = None) -> bool:
    """Standard Webhooks verification exactly as Whatnot documents it.

    https://developers.whatnot.com/getting-started/webhooks ("Verifying without a library"):
    remove the ``wn_wh_`` prefix and base64-decode the rest of the secret; the signed content is
    ``{webhook-id}.{webhook-timestamp}.{raw body}``; HMAC-SHA256, base64; the delivery is valid if
    any space-separated ``v1,<signature>`` entry matches (constant time); reject a timestamp more
    than 5 minutes from now. Anything missing or malformed is a failed verification.
    """

    if not (raw_body and webhook_id and timestamp and signature_header and secret):
        return False
    if not secret.startswith(WEBHOOK_SECRET_PREFIX):
        return False
    try:
        key = base64.b64decode(secret[len(WEBHOOK_SECRET_PREFIX):], validate=True)
        sent_at = int(timestamp)
    except (ValueError, binascii.Error):
        return False
    if len(key) < 16 or not timestamp.isascii() or not timestamp.isdigit():
        return False
    if abs((time.time() if now is None else now) - sent_at) > WEBHOOK_TOLERANCE_SECONDS:
        return False
    signed = f"{webhook_id}.{timestamp}.".encode("utf-8") + raw_body
    expected = base64.b64encode(hmac.digest(key, signed, hashlib.sha256)).decode("ascii")
    valid = False
    for entry in signature_header.split(" "):
        version, _, signature = entry.partition(",")
        if version == "v1" and hmac.compare_digest(signature.encode("utf-8"), expected.encode("ascii")):
            valid = True
    return valid


# --- Orders -------------------------------------------------------------------

def order_lines(order_id: str, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Validated lines for tcg.record_whatnot_order. Raises ValueError on anything unexpected."""

    if not items:
        raise ValueError("Whatnot order has no items")
    lines = []
    for item in items:
        if str(item.get("order_id") or "") != order_id:
            raise ValueError("Whatnot order item belongs to another order")
        quantity = item.get("quantity")
        if not isinstance(quantity, int) or isinstance(quantity, bool) or quantity != 1:
            raise ValueError("Drop Rate lists one physical card per Whatnot product")
        try:
            product_id = whatnot_id(item.get("product_id"), "product id")
            order_item_id = whatnot_id(item.get("id"), "order item id")
        except WhatnotApiError as exc:
            raise ValueError("Whatnot order item has no usable product or item id") from exc
        price = money_minor(item.get("unit_price"))
        if price < 1:
            raise ValueError("Whatnot order item has no price")
        lines.append({"product_id": product_id, "order_item_id": order_item_id, "sale_price_minor": price})
    return lines


def _placed_at(order: dict[str, Any]) -> datetime:
    try:
        return datetime.fromisoformat(str(order.get("created_at") or "").replace("Z", "+00:00"))
    except ValueError:
        return datetime.now(timezone.utc)


def _system_actor(settings: Any) -> UUID | None:
    actor = getattr(settings, "catalogue_maintenance_actor_user_id", None)
    return UUID(str(actor)) if actor else None


async def _recorded_orders(pool: Any, whatnot_order_ids: list[str]) -> dict[str, dict[str, str]]:
    """Whatnot order id -> {"order_id", "status"} for the orders Drop Rate has recorded.

    Whether an order is recorded comes from the Whatnot order links; its status
    is read as the system admin. If that cannot be read the order is treated as
    still PAID, the cautious answer for everything that uses this.
    """

    if not whatnot_order_ids:
        return {}
    async with pool.acquire() as connection:
        links = await connection.fetch(
            "select distinct whatnot_order_id, order_id from tcg.whatnot_order_item_links "
            "where whatnot_order_id = any($1::text[])", whatnot_order_ids)
    found = {row["whatnot_order_id"]: {"order_id": str(row["order_id"]), "status": "PAID"} for row in links}
    actor = _system_actor(get_settings())
    if found and actor is not None:
        async with user_connection(pool, actor, "whatnot-orders") as connection:
            rows = await connection.fetch(
                "select id, status from tcg.orders where id = any($1::uuid[])",
                [value["order_id"] for value in found.values()])
        statuses = {str(row["id"]): row["status"] for row in rows}
        for value in found.values():
            value["status"] = statuses.get(value["order_id"], "PAID")
    return found


async def _apply_order(pool: Any, client: WhatnotClient, order: dict[str, Any]) -> dict[str, Any]:
    from .ebay_sales import _zero_shopify_for_ebay_sale, withdraw_ebay_for_inventory

    order_id = whatnot_id(order.get("id"), "order id")
    status = str(order.get("status") or "")
    if status in WAITING_STATUSES:
        return {"action": "ORDER_PENDING", "order_id": None, "inventory_ids": []}
    if status in NOT_SOLD_STATUSES:
        recorded = (await _recorded_orders(pool, [order_id])).get(order_id)
        if recorded is None:
            return {"action": "ORDER_NOT_SOLD", "order_id": None, "inventory_ids": []}
        if recorded["status"] in {"CANCELLED", "REFUNDED"}:
            # Drop Rate has recorded the refund or cancellation: nothing is held any more.
            await clear_channel_alert(pool, WHATNOT_ORDER_CANCELLED, order_id)
            return {"action": "ORDER_NOT_SOLD", "order_id": None, "inventory_ids": []}
        # Drop Rate recorded this sale and Whatnot now says it did not complete.
        # Nothing is undone automatically; the order's money is held for a person.
        await raise_channel_alert(pool, WHATNOT_ORDER_CANCELLED, order_id,
                                  metadata={"order_id": recorded["order_id"], "whatnot_status": status})
        return {"action": "CANCELLED_AFTER_SALE", "order_id": recorded["order_id"], "inventory_ids": []}
    if status not in SOLD_STATUSES:
        raise ValueError("Whatnot order has a status Drop Rate does not know")

    lines = order_lines(order_id, await client.list_order_items(order_id))
    async with pool.acquire() as connection:
        raw = await connection.fetchval(
            "select tcg.record_whatnot_order($1,$2,$3::jsonb)", order_id, _placed_at(order), json.dumps(lines))
    result = json.loads(raw) if isinstance(raw, str) else dict(raw)
    if result["action"] == "CHANNEL_CONFLICT":
        raise WhatnotChannelConflict(UUID(str(result["link_id"])), str(result["state"]))
    inventory_ids = [str(value) for value in result["inventory_ids"]]
    # The sale is committed. Take the card off the other channels through the
    # same two functions an eBay sale and a Shopify sale use.
    await _zero_shopify_for_ebay_sale(pool, inventory_ids, channel="WHATNOT")
    await withdraw_ebay_for_inventory(pool, inventory_ids, reason="WHATNOT_SOLD")
    return {**result, "inventory_ids": inventory_ids}


async def _finish_events(pool: Any, order_id: str, status: str, code: str | None) -> None:
    async with pool.acquire() as connection:
        await connection.execute(
            """
            update tcg.whatnot_webhook_events
            set status=$2, last_error_code=$3, attempts=attempts+1,
                processed_at=case when $2 in ('PROCESSED','FAILED') then clock_timestamp() else processed_at end
            where whatnot_order_id=$1 and status in ('RECEIVED','FAILED')
            """,
            order_id, status, code)


async def process_whatnot_order(pool: Any, order_id: str) -> dict[str, Any]:
    """Read one order back from Whatnot and bring Drop Rate and the other channels in line. Never raises."""

    settings = get_settings()
    if not sync_enabled(settings):
        return {"action": "SYNC_OFF"}
    try:
        client = _client(settings)
        result = await _apply_order(pool, client, await client.get_order(order_id))
    except WhatnotChannelConflict as exc:
        # A buyer bought on Whatnot a card that is already sold, held or withdrawn
        # elsewhere. Nothing is sold twice; a person must cancel or fulfil it.
        await _mark_link_error(pool, exc.link_id, f"CHANNEL_CONFLICT_{exc.status}")
        await _finish_events(pool, order_id, "FAILED", "CHANNEL_CONFLICT")
        await raise_channel_alert(pool, WHATNOT_ORDER_CONFLICT, order_id, metadata={"state": str(exc.status)[:60]})
        return {"action": "CHANNEL_CONFLICT"}
    except ShopifyApiError:
        await _finish_events(pool, order_id, "FAILED", "SHOPIFY_NOT_UPDATED")
        await raise_channel_alert(pool, WHATNOT_SALE_SHOPIFY_NOT_UPDATED, order_id)
        return {"action": "FAILED", "reason": "SHOPIFY_NOT_UPDATED"}
    except EbaySellApiError:
        await _finish_events(pool, order_id, "FAILED", "EBAY_NOT_UPDATED")
        await raise_channel_alert(pool, WHATNOT_SALE_EBAY_NOT_UPDATED, order_id)
        return {"action": "FAILED", "reason": "EBAY_NOT_UPDATED"}
    except WhatnotApiError as exc:
        # Whatnot could not be read: nothing was recorded; the next pass asks again.
        await _finish_events(pool, order_id, "FAILED", exc.reason)
        if not exc.retryable:
            await raise_channel_alert(pool, WHATNOT_ORDER_NOT_RECORDED, order_id, metadata={"reason": exc.reason})
        return {"action": "FAILED", "reason": exc.reason}
    except (ValueError, asyncpg.CheckViolationError) as exc:
        # The order itself is not one Drop Rate can record (a product it does not
        # manage, more than one of a card, not pounds): for a person, not for retries.
        logger.warning("WHATNOT_ORDER_NOT_RECORDED order=%s type=%s", order_id, type(exc).__name__)
        await _finish_events(pool, order_id, "FAILED", "ORDER_NOT_RECORDED")
        await raise_channel_alert(pool, WHATNOT_ORDER_NOT_RECORDED, order_id)
        return {"action": "FAILED", "reason": "ORDER_NOT_RECORDED"}
    except Exception as exc:  # noqa: BLE001 - runs in the background: never lose a failure silently
        logger.error("WHATNOT_ORDER_PROCESSING_ERROR order=%s type=%s", order_id, type(exc).__name__)
        try:
            await _finish_events(pool, order_id, "FAILED", "PROCESSING_ERROR")
        except Exception:  # noqa: BLE001
            logger.error("WHATNOT_EVENT_NOT_MARKED order=%s", order_id)
        return {"action": "FAILED", "reason": "PROCESSING_ERROR"}
    if result["action"] == "ORDER_PENDING":
        await _finish_events(pool, order_id, "RECEIVED", "ORDER_PENDING")
        return result
    await _finish_events(pool, order_id, "PROCESSED", None)
    for code in (WHATNOT_SALE_SHOPIFY_NOT_UPDATED, WHATNOT_SALE_EBAY_NOT_UPDATED, WHATNOT_ORDER_NOT_RECORDED):
        await clear_channel_alert(pool, code, order_id)
    return result


_background: set[asyncio.Task] = set()


def _spawn(coroutine: Any) -> None:
    task = asyncio.create_task(coroutine)
    _background.add(task)
    task.add_done_callback(_background.discard)


async def drain_background() -> None:
    """Wait for webhook work started by this process (tests and shutdown)."""

    while _background:
        await asyncio.gather(*list(_background), return_exceptions=True)


@router.post("/webhooks", status_code=204)
async def whatnot_webhook(request: Request) -> Response:
    """Whatnot webhook receiver. Unsigned, badly signed or stale deliveries are rejected.

    https://developers.whatnot.com/getting-started/webhooks: answer 2xx quickly (Whatnot times out
    after 5 seconds) and work afterwards; deduplicate on ``webhook-id``; answer 4xx when
    verification fails; ignore topics we do not know.
    """

    settings = get_settings()
    secret = getattr(settings, "whatnot_webhook_secret", None)
    if not secret:
        raise HTTPException(status_code=503, detail="Whatnot webhooks are not configured")
    body = await request.body()
    if not body or len(body) > MAX_WEBHOOK_BYTES:
        raise HTTPException(status_code=413, detail="Invalid Whatnot webhook size")
    webhook_id = (request.headers.get("webhook-id") or "").strip()
    if not verify_whatnot_signature(
            body, webhook_id=webhook_id, timestamp=request.headers.get("webhook-timestamp"),
            signature_header=request.headers.get("webhook-signature"), secret=secret):
        raise HTTPException(status_code=401, detail="Invalid Whatnot webhook signature")
    if len(webhook_id) > 200:
        raise HTTPException(status_code=400, detail="Invalid Whatnot webhook id")
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=400, detail="Invalid Whatnot webhook JSON") from exc
    topic = str(payload.get("type") or "").strip() if isinstance(payload, dict) else ""
    seller_id = str(payload.get("seller_id") or "").strip() if isinstance(payload, dict) else ""
    if not topic or len(topic) > 100 or not seller_id or len(seller_id) > 40:
        raise HTTPException(status_code=400, detail="Invalid Whatnot webhook envelope")
    expected_seller = getattr(settings, "whatnot_seller_id", None)
    if expected_seller and seller_id != str(expected_seller):
        raise HTTPException(status_code=409, detail="Whatnot webhook is for another seller")
    order_id = None
    if topic in ORDER_TOPICS:
        data = payload.get("data")
        try:
            order_id = whatnot_id(data.get("id") if isinstance(data, dict) else None, "order id")
        except WhatnotApiError as exc:
            raise HTTPException(status_code=400, detail="Whatnot order webhook has no order id") from exc
    try:
        event_at = datetime.fromisoformat(str(payload.get("timestamp") or "").replace("Z", "+00:00"))
    except ValueError:
        event_at = None

    payload_hash = hashlib.sha256(body).hexdigest()
    pool = request.app.state.db_pool
    async with pool.acquire() as connection:
        inserted = await connection.fetchval(
            """
            insert into tcg.whatnot_webhook_events(
              webhook_id,topic,whatnot_order_id,seller_id,payload_sha256,signature_verified,status,event_at
            ) values ($1,$2,$3,$4,$5,true,$6,$7)
            on conflict (webhook_id) do nothing
            returning webhook_id
            """,
            webhook_id, topic, order_id, seller_id, payload_hash,
            "RECEIVED" if order_id else "IGNORED", event_at)
        if inserted is None:
            existing = await connection.fetchrow(
                "select payload_sha256,status from tcg.whatnot_webhook_events where webhook_id=$1", webhook_id)
            if existing is None or existing["payload_sha256"] != payload_hash:
                raise HTTPException(status_code=409, detail="Whatnot webhook id payload mismatch")
            # A retry of a delivery we already hold: nothing is done twice.
            return Response(status_code=204)
    if order_id and sync_enabled(settings):
        _spawn(process_whatnot_order(pool, order_id))
    # With the sync switch off the verified event is kept and nothing is called;
    # the reconciliation pass picks it up once the switch is on.
    return Response(status_code=204)


# --- Reconciliation -------------------------------------------------------------

async def _orders_with_a_person(pool: Any, whatnot_order_ids: list[str]) -> set[str]:
    """Orders with an open conflict / not-recorded alert: a person decides, the poll does not retry them."""

    actor = _system_actor(get_settings())
    if not whatnot_order_ids or actor is None:
        return set()
    async with user_connection(pool, actor, "whatnot-reconcile") as connection:
        rows = await connection.fetch(
            """
            select metadata->>'order_reference' as reference from tcg.action_required_items
            where status='OPEN' and code = any($1::text[]) and metadata->>'order_reference' = any($2::text[])
            """,
            [WHATNOT_ORDER_CONFLICT, WHATNOT_ORDER_NOT_RECORDED], whatnot_order_ids)
    return {row["reference"] for row in rows}


async def reconcile_whatnot_orders(pool: Any) -> dict[str, int]:
    """Catch what a webhook did not deliver: retry stored events, then read Whatnot's newest orders.

    https://developers.whatnot.com/getting-started/webhooks ("Keep an endpoint for reconciliation").
    """

    counts = {"events_retried": 0, "orders_seen": 0, "orders_processed": 0, "failed": 0}
    settings = get_settings()
    if not sync_enabled(settings):
        return counts
    try:
        counts.update(await withdraw_whatnot_listings_no_longer_for_sale(pool))
    except asyncpg.PostgresError as exc:
        logger.error("WHATNOT_STOCK_SWEEP_FAILED type=%s", type(exc).__name__)
        counts["failed"] += 1
    async with pool.acquire() as connection:
        waiting = await connection.fetch(
            """
            select whatnot_order_id from tcg.whatnot_webhook_events
            where status in ('RECEIVED','FAILED') and whatnot_order_id is not null and attempts < $1
              and coalesce(last_error_code,'') not in ('CHANNEL_CONFLICT','ORDER_NOT_RECORDED')
            group by whatnot_order_id order by min(received_at) limit 25
            """,
            EVENT_MAX_ATTEMPTS)
    done: set[str] = set()
    for row in waiting:
        counts["events_retried"] += 1
        done.add(row["whatnot_order_id"])
        if (await process_whatnot_order(pool, row["whatnot_order_id"])).get("action") == "FAILED":
            counts["failed"] += 1
    try:
        orders, _ = await _client(settings).list_recent_orders(max_pages=RECONCILE_ORDER_PAGES)
    except WhatnotApiError as exc:
        logger.warning("WHATNOT_RECONCILE_READ_FAILED reason=%s", exc.reason)
        counts["failed"] += 1
        return counts
    by_id: dict[str, str] = {}
    for order in orders:
        try:
            by_id[whatnot_id(order.get("id"), "order id")] = str(order.get("status") or "")
        except WhatnotApiError:
            counts["failed"] += 1
    counts["orders_seen"] = len(by_id)
    recorded = await _recorded_orders(pool, list(by_id))
    parked = await _orders_with_a_person(pool, list(by_id))
    for order_id, status in by_id.items():
        if order_id in done or order_id in parked:
            continue
        missed_sale = status in SOLD_STATUSES and order_id not in recorded
        # A recorded sale Whatnot now shows as cancelled or failed: hold it, or
        # lift the hold once the refund has been recorded in Drop Rate.
        cancelled_sale = status in NOT_SOLD_STATUSES and order_id in recorded
        if missed_sale or cancelled_sale:
            counts["orders_processed"] += 1
            if (await process_whatnot_order(pool, order_id)).get("action") in {"FAILED", "CHANNEL_CONFLICT"}:
                counts["failed"] += 1
    return counts


async def run_whatnot_reconciliation_loop(pool: Any) -> None:
    """Every five minutes while the sync switch is on. Started by main.py only when it is on."""

    await asyncio.sleep(RECONCILE_FIRST_DELAY_SECONDS)
    while True:
        try:
            counts = await reconcile_whatnot_orders(pool)
            if any(counts.values()):
                logger.info("WHATNOT_RECONCILE %s", " ".join(f"{k}={v}" for k, v in counts.items()))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - background loop must keep running
            logger.error("WHATNOT_RECONCILE_LOOP_FAILED type=%s", type(exc).__name__)
        await asyncio.sleep(RECONCILE_LOOP_SECONDS)


# --- Founder routes -----------------------------------------------------------

@router.get("/seller-status", dependencies=[Depends(require_platform_admin_request)])
async def whatnot_seller_status() -> dict[str, Any]:
    """Setup checklist for the founder: names of what is missing, and a live check of the token."""

    settings = get_settings()
    status: dict[str, Any] = {
        **channel_status(settings),
        "missing": _publish_missing(settings),
        "publish_enabled": bool(getattr(settings, "whatnot_publish_enabled", False)),
        "seller_sync_enabled": bool(getattr(settings, "whatnot_seller_sync_enabled", False)),
        "fee_recording_enabled": bool(getattr(settings, "whatnot_fee_recording_enabled", False)),
        "account": None, "account_error": None,
    }
    if not sync_enabled(settings):
        return status  # no outbound call while the sync switch is off
    try:
        client = _client(settings)
        account = await client.get_me()
        profiles = await client.list_dimension_profiles()
        configured = str(getattr(settings, "whatnot_dimension_profile_id", "") or "")
        expected = getattr(settings, "whatnot_seller_id", None)
        status["account"] = {
            "seller_currency": account["seller_currency"],
            "country_code": account["country_code"],
            "currency_is_gbp": account["seller_currency"] == "GBP",
            "seller_id_matches": None if not expected else account["id"] == str(expected),
            "dimension_profile_found": any(str(profile.get("id") or "") == configured for profile in profiles),
        }
    except WhatnotApiError as exc:
        status["account_error"] = exc.reason
    return status


@router.post("/listings/{inventory_id}", dependencies=[Depends(require_platform_admin_request)])
async def publish_whatnot_listing(
    inventory_id: UUID, payload: WhatnotListRequest, request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict[str, Any]:
    return await publish_inventory_to_whatnot(
        request.app.state.db_pool, inventory_id=inventory_id, expected_version=payload.version,
        user_id=user.user_id, request_id=request.state.request_id)


@router.post("/listings/{inventory_id}/end", dependencies=[Depends(require_platform_admin_request)])
async def end_whatnot_listing(inventory_id: UUID, request: Request) -> dict[str, Any]:
    """Take one live Whatnot listing off sale while the card stays for sale elsewhere."""

    settings = get_settings()
    if not sync_enabled(settings):
        raise HTTPException(status_code=409, detail="Whatnot stock sync is not switched on")
    try:
        await withdraw_whatnot_for_inventory(request.app.state.db_pool, [str(inventory_id)], reason="OWNER_ENDED")
    except WhatnotApiError as exc:
        raise HTTPException(status_code=502 if exc.retryable else 409,
                            detail={"reason": exc.reason, "message": exc.detail}) from exc
    async with request.app.state.db_pool.acquire() as connection:
        state = await connection.fetchval(
            "select state from tcg.whatnot_inventory_links where inventory_id=$1", inventory_id)
    if state is None:
        raise HTTPException(status_code=404, detail="This item has no Whatnot listing")
    return {"inventory_id": str(inventory_id), "channel": "WHATNOT", "status": state}


@router.post("/reconcile", dependencies=[Depends(require_platform_admin_request)])
async def reconcile_whatnot_now(request: Request) -> dict[str, int]:
    if not sync_enabled(get_settings()):
        raise HTTPException(status_code=409, detail="Whatnot stock sync is not switched on")
    return await reconcile_whatnot_orders(request.app.state.db_pool)
