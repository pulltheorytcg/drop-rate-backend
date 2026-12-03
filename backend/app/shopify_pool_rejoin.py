"""Put an archived copy back on the pooled (shared) Shopify listing it left.

A raw card that was pooled (its link moved under ``shopify-pool:<fingerprint>``
and onto one shared product/variant) and was later taken off sale (Stop
selling, refund, return) keeps an ARCHIVED link that still points at the
shared variant. Single-copy publication refuses it, because writing a
single-copy product over a shared one would change what other copies are
listed as. Until 3 Dec 2026 nothing put such a copy back; Sell said "Drop Rate
has to put it back on that listing" and the card stayed off sale.

``rejoin_archived_pool_member`` runs inside ``publish_inventory_to_shopify``
(so both Sell and the background Shopify pass use it) when the copy's link is
ARCHIVED under a pooled listing key:

* **Pool product still at Shopify:** the shared variant's available stock is
  raised by exactly one with a compare-and-set write (``changeFromQuantity`` =
  the number of copies live on it now, counted across every owner by a
  SECURITY DEFINER read), everything is read back, and only then the link goes
  ARCHIVED -> PUBLISHED through ``tcg.rejoin_shopify_raw_pool_member``, which
  re-checks the live members it was told about. A pool product that was parked
  (DRAFT or ARCHIVED) is made ACTIVE again only when it was parked because its
  stock reached zero: no copy live on it, zero stock, and nothing else wrong.
* **One price per pool:** all copies on the shared variant sell at one price.
  If other copies are live and this copy's saved price is different, the
  re-join is refused with the pool price in the reason; the shared price is
  never changed under other copies. With no other copy live, the shared price
  is set to this copy's own price (it affects no one else).
* **Pool product gone at Shopify:** the caller publishes the copy as its own
  single listing through the normal path and the link is repointed with
  ``tcg.relink_archived_shopify_link`` (refused if any copy is still live
  on the vanished product).

Anything unexpected fails closed before a remote write, or is undone
(compensated) and re-raised after one. A retry after success returns
``ALREADY_LINKED`` before this module runs; a double tap is serialized by the
per-item publication lock and the per-pool advisory lock.
"""

from __future__ import annotations

import json
import logging
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping
from uuid import UUID

import asyncpg
from fastapi import HTTPException

from .shopify_client import ShopifyApiError
from .shopify_pool_join import new_copy_blockers
from .shopify_pooling import _clean, _money, pooled_product_description_html, raw_pool_identity

logger = logging.getLogger(__name__)

POOL_KEY_PREFIX = "shopify-pool:"
REJOIN_FUNCTION_SIGNATURE = (
    "tcg.rejoin_shopify_raw_pool_member(uuid,uuid,integer,uuid,uuid,text,uuid,integer,bigint,jsonb)"
)
CONTEXT_FUNCTION_SIGNATURE = "tcg.shopify_pool_rejoin_context(uuid,uuid,integer,uuid,uuid)"
DETACH_FUNCTION_SIGNATURE = (
    "tcg.relink_archived_shopify_link("
    "uuid,uuid,integer,uuid,uuid,text,uuid,integer,text,text,text,text,text,text,text,bigint)"
)
POOL_PRODUCT_MISSING = "POOL_PRODUCT_MISSING"
PARKED_STATUSES = {"DRAFT", "ARCHIVED"}

# Seller-facing reasons (Sell shows them as they are).
UNAVAILABLE_REASON = (
    "Not on sale yet: this copy used to share a Shopify listing with other copies of the same card, "
    "and Drop Rate has to put it back on that listing. Nothing else is needed from you."
)
CHECK_REASON = (
    "Not on sale yet: the shared Shopify listing for this card needs a check by Drop Rate before "
    "this copy can go back on it. Nothing else is needed from you."
)
BUSY_REASON = (
    "Not on sale yet: the shared Shopify listing for this card is busy (an order or another update "
    "is in progress). Drop Rate will try again automatically."
)
SHOPIFY_FAILED_REASON = (
    "Not on sale yet: Shopify did not confirm the change, so Drop Rate undid it. "
    "It will try again automatically."
)


def is_archived_pool_link(link: Mapping[str, Any] | None) -> bool:
    return bool(
        isinstance(link, Mapping)
        and link.get("sync_state") == "ARCHIVED"
        and str(link.get("listing_key") or "").startswith(POOL_KEY_PREFIX)
        and not link.get("test_mode")
    )


def price_mismatch_reason(pool_price_minor: int) -> str:
    return (
        f"Not on sale yet: other copies of this card are on sale together on one Shopify listing at "
        f"£{_money(pool_price_minor)}. One listing has one price, so set this copy's price to "
        f"£{_money(pool_price_minor)} to put it back on sale with them."
    )


def _refuse(status: int, code: str, message: str, seller_reason: str, *, retryable: bool,
            **extra: Any) -> HTTPException:
    detail = {"message": message, "reason_code": code, "seller_reason": seller_reason,
              "retryable": retryable}
    detail.update(extra)
    return HTTPException(status_code=status, detail=detail)


def _price_minor(value: Any) -> int | None:
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    minor = amount * 100
    if minor != minor.to_integral_value():
        return None
    return int(minor)


def _single_variant(snapshot: Mapping[str, Any]) -> dict[str, Any] | None:
    variants = snapshot.get("variants")
    nodes = variants.get("nodes") if isinstance(variants, Mapping) else None
    if not isinstance(nodes, list) or len(nodes) != 1 or not isinstance(nodes[0], dict):
        return None
    return nodes[0]


def pool_snapshot_problems(
    snapshot: Mapping[str, Any],
    link: Mapping[str, Any],
    *,
    pool_sku: str,
    live_count: int,
) -> tuple[list[str], bool]:
    """Return (problems, retryable) for the pooled product's current state."""

    variant = _single_variant(snapshot)
    if variant is None:
        return ["pooled product does not have exactly one variant"], False
    inventory_item = variant.get("inventoryItem")
    if not isinstance(inventory_item, Mapping):
        return ["pooled product has no inventory item"], False
    problems: list[str] = []
    if str(variant.get("id")) != str(link["shopify_variant_gid"]):
        problems.append("pooled variant changed")
    if str(inventory_item.get("id")) != str(link["shopify_inventory_item_gid"]):
        problems.append("pooled inventory item changed")
    if inventory_item.get("tracked") is not True:
        problems.append("pooled stock is not tracked")
    if str(variant.get("inventoryPolicy") or "").upper() != "DENY":
        problems.append("pooled listing allows overselling")
    if str(inventory_item.get("sku") or "") != pool_sku:
        problems.append("pooled SKU differs")
    if _price_minor(variant.get("price")) is None:
        problems.append("pooled price is unreadable")
    status = str(snapshot.get("status") or "").upper()
    if status not in {"ACTIVE", *PARKED_STATUSES}:
        problems.append(f"pooled product status {status or 'unknown'}")
    elif status in PARKED_STATUSES and live_count:
        problems.append("pooled product is not ACTIVE but copies are live on it")
    try:
        pooled_product_description_html(str(snapshot.get("descriptionHtml") or ""))
    except ValueError:
        problems.append("pooled description is not a recognised Drop Rate description")
    if problems:
        return problems, False
    quantity = int(variant.get("inventoryQuantity") or 0)
    if quantity < live_count:
        # A checkout is holding a unit; the next attempt retries.
        return ["pooled stock is below its live copies"], True
    if quantity > live_count:
        # More stock than copies on sale: never add to it (it may be a unit
        # from an interrupted attempt). A person checks.
        return ["pooled stock is above its live copies"], False
    return [], False


async def functions_installed(connection: asyncpg.Connection) -> bool:
    return bool(await connection.fetchval(
        "select to_regprocedure($1) is not null and to_regprocedure($2) is not null "
        "and to_regprocedure($3) is not null",
        REJOIN_FUNCTION_SIGNATURE,
        CONTEXT_FUNCTION_SIGNATURE,
        DETACH_FUNCTION_SIGNATURE,
    ))


async def relink_function_installed(connection: asyncpg.Connection) -> bool:
    """True once the migration's relink function exists (checked before any remote write)."""
    return bool(await connection.fetchval("select to_regprocedure($1) is not null", DETACH_FUNCTION_SIGNATURE))


async def rejoin_archived_pool_member(
    connection: asyncpg.Connection,
    shopify: Any,
    *,
    settings: Any,
    item: Mapping[str, Any],
    existing: Mapping[str, Any],
    inventory_id: UUID,
    owner_id: UUID,
    actor_user_id: UUID | None,
    automation_event_id: UUID | None,
    request_id: str,
) -> dict[str, Any]:
    """Re-join the pool, or return ``{"status": POOL_PRODUCT_MISSING}``.

    Raises ``HTTPException`` with ``detail.seller_reason`` when the copy cannot
    go back on sale now (fail closed).
    """

    if not getattr(settings, "shopify_join_existing_pool_enabled", False) or not await functions_installed(connection):
        raise _refuse(409, "POOL_REJOIN_UNAVAILABLE", "Pool re-join is not available",
                      UNAVAILABLE_REASON, retryable=False)
    blockers = new_copy_blockers(item, settings=settings)
    if blockers:
        raise _refuse(422, "POOL_REJOIN_NOT_ELIGIBLE", "; ".join(blockers), CHECK_REASON,
                      retryable=False, missing=blockers)
    pool = raw_pool_identity(item)
    listing_key = str(existing.get("listing_key") or "")
    if listing_key != pool["listing_key"]:
        # The card, language or condition changed since it was pooled.
        raise _refuse(409, "POOL_IDENTITY_CHANGED", "Copy no longer matches its pooled listing",
                      CHECK_REASON, retryable=False)
    if (_clean(existing.get("shop_domain")) != _clean(settings.shopify_shop_domain)
            or _clean(existing.get("shopify_location_gid")) != _clean(settings.shopify_location_gid)
            or _clean(existing.get("shopify_publication_gid")) != _clean(settings.shopify_publication_gid)):
        raise _refuse(409, "POOL_SETTINGS_CHANGED", "Pooled listing uses another shop, location or publication",
                      CHECK_REASON, retryable=False)

    if not await connection.fetchval("select pg_try_advisory_lock(hashtextextended($1,0))", listing_key):
        raise _refuse(503, "POOL_BUSY", "The pooled listing is being updated", BUSY_REASON, retryable=True)
    try:
        return await _rejoin_locked(
            connection, shopify, settings=settings, item=item, pool=pool, inventory_id=inventory_id,
            owner_id=owner_id, actor_user_id=actor_user_id, automation_event_id=automation_event_id,
            request_id=request_id)
    finally:
        await connection.fetchval("select pg_advisory_unlock(hashtextextended($1,0))", listing_key)


async def _rejoin_locked(
    connection: asyncpg.Connection,
    shopify: Any,
    *,
    settings: Any,
    item: Mapping[str, Any],
    pool: Mapping[str, str],
    inventory_id: UUID,
    owner_id: UUID,
    actor_user_id: UUID | None,
    automation_event_id: UUID | None,
    request_id: str,
) -> dict[str, Any]:
    context = await connection.fetchval(
        "select tcg.shopify_pool_rejoin_context($1,$2,$3,$4,$5)",
        inventory_id, owner_id, int(item["version"]), actor_user_id, automation_event_id)
    if isinstance(context, str):
        context = json.loads(context)
    link = context.get("link") if isinstance(context, dict) else None
    if not isinstance(link, dict) or link.get("listing_key") != pool["listing_key"]:
        raise _refuse(409, "POOL_LINK_CHANGED", "Shopify link changed", CHECK_REASON, retryable=True)
    if link.get("sync_state") == "PUBLISHED":
        return {"status": "ALREADY_LINKED", "link": link}
    if link.get("sync_state") != "ARCHIVED" or link.get("test_mode"):
        raise _refuse(409, "POOL_LINK_CHANGED", "Shopify link changed", CHECK_REASON, retryable=True)
    if link.get("reserved"):
        raise _refuse(503, "POOL_BUSY", "This copy's link is reserved by an order", BUSY_REASON, retryable=True)
    members = [member for member in (context.get("members") or []) if isinstance(member, dict)]
    if any(member.get("reserved") for member in members):
        raise _refuse(503, "POOL_BUSY", "An order is reserving a pooled copy", BUSY_REASON, retryable=True)
    if int(context.get("other_live_on_product") or 0):
        raise _refuse(409, "POOL_NEEDS_CHECK", "Pooled product has live copies on another variant",
                      CHECK_REASON, retryable=False)
    for member in members:
        if (member.get("sellable") is not True
                or _clean(member.get("shopify_product_gid")) != _clean(link["shopify_product_gid"])
                or _clean(member.get("shopify_inventory_item_gid")) != _clean(link["shopify_inventory_item_gid"])
                or _clean(member.get("shopify_location_gid")) != _clean(link["shopify_location_gid"])
                or _clean(member.get("shopify_publication_gid")) != _clean(link["shopify_publication_gid"])):
            raise _refuse(409, "POOL_NEEDS_CHECK", "A live pooled copy does not match the shared listing",
                          CHECK_REASON, retryable=False)

    product_id = str(link["shopify_product_gid"])
    snapshot = await shopify.find_product_snapshot(product_id)
    if snapshot is None:
        if members:
            raise _refuse(409, "POOL_NEEDS_CHECK", "Pooled product is missing but copies are live on it",
                          CHECK_REASON, retryable=False)
        return {"status": POOL_PRODUCT_MISSING, "link": link}

    live_count = len(members)
    problems, retryable = pool_snapshot_problems(snapshot, link, pool_sku=pool["sku"], live_count=live_count)
    if problems:
        logger.warning("SHOPIFY_POOL_REJOIN_REFUSED inventory_id=%s product=%s problems=%s",
                       inventory_id, product_id, "; ".join(problems))
        if retryable:
            raise _refuse(503, "POOL_BUSY", "; ".join(problems), BUSY_REASON, retryable=True)
        raise _refuse(409, "POOL_NEEDS_CHECK", "; ".join(problems), CHECK_REASON, retryable=False)

    variant = _single_variant(snapshot) or {}
    remote_price = int(_price_minor(variant.get("price")))
    own_price = int(item["store_price_minor"])
    status = str(snapshot.get("status") or "").upper()
    if members:
        if any(member.get("store_price_minor") is None or int(member["store_price_minor"]) != remote_price
               for member in members):
            raise _refuse(409, "POOL_NEEDS_CHECK", "Live pooled copies disagree with the shared price",
                          CHECK_REASON, retryable=False)
        if own_price != remote_price:
            # One listing, one price: never move it under other copies.
            raise _refuse(409, "POOL_PRICE_MISMATCH",
                          "Copy's Store Price differs from the live pooled price",
                          price_mismatch_reason(remote_price), retryable=False,
                          pool_price_minor=remote_price, store_price_minor=own_price)
    if status == "ACTIVE" and not await shopify.product_published_on_publication(
            product_id=product_id, publication_id=str(link["shopify_publication_gid"])):
        raise _refuse(409, "POOL_NEEDS_CHECK", "Active pooled product is not on the store publication",
                      CHECK_REASON, retryable=False)

    reactivate = status in PARKED_STATUSES  # only reachable with no live copies
    new_price = own_price if not members else remote_price
    description = str(snapshot.get("descriptionHtml") or "")
    pooled_description = pooled_product_description_html(description)
    new_quantity = live_count + 1
    inventory_item_id = str(link["shopify_inventory_item_gid"])
    location_id = str(link["shopify_location_gid"])
    publication_id = str(link["shopify_publication_gid"])
    operation = f"pool-rejoin:{inventory_id}:v{item['version']}:l{link['version']}"
    changed = {"price": False, "description": False, "quantity": False, "status": False, "published": False}

    try:
        if new_price != remote_price:
            await shopify.update_variant_pool_identity(
                product_id=product_id, variant_id=str(link["shopify_variant_gid"]),
                price=_money(new_price), sku=pool["sku"])
            changed["price"] = True
        if _clean(pooled_description) != _clean(description):
            await shopify.update_product(product_id=product_id, product={"descriptionHtml": pooled_description})
            changed["description"] = True
        # Exactly one more unit, only if nobody changed stock meanwhile.
        await shopify.set_inventory_quantity(
            inventory_item_id=inventory_item_id, location_id=location_id, quantity=new_quantity,
            idempotency_key=f"{operation}:quantity", change_from_quantity=live_count)
        changed["quantity"] = True
        if reactivate:
            await shopify.set_product_status(product_id=product_id, status="ACTIVE")
            changed["status"] = True
            await shopify.publish_product(product_id=product_id, publication_id=publication_id)
            changed["published"] = True

        verified = await shopify.get_product_snapshot(product_id)
        verified_variant = _single_variant(verified) or {}
        verified_item = verified_variant.get("inventoryItem") or {}
        if str(verified.get("status") or "").upper() != "ACTIVE":
            raise RuntimeError("Pooled product is not ACTIVE after the re-join")
        if int(verified_variant.get("inventoryQuantity") or 0) != new_quantity:
            raise RuntimeError("Pooled stock did not persist")
        if _price_minor(verified_variant.get("price")) != new_price:
            raise RuntimeError("Pooled price did not persist")
        if str(verified_item.get("sku") or "") != pool["sku"] or str(verified_item.get("id")) != inventory_item_id:
            raise RuntimeError("Pooled variant identity changed")
        if not await shopify.product_published_on_publication(product_id=product_id, publication_id=publication_id):
            raise RuntimeError("Pooled product is not on the store publication")

        async with connection.transaction():
            saved = await connection.fetchval(
                "select tcg.rejoin_shopify_raw_pool_member($1,$2,$3,$4,$5,$6,$7,$8,$9,$10::jsonb)",
                inventory_id, owner_id, int(item["version"]), actor_user_id, automation_event_id,
                request_id, UUID(str(link["id"])), int(link["version"]), new_price,
                json.dumps([{"link_id": str(member["link_id"]), "version": int(member["version"])}
                            for member in members]))
        if isinstance(saved, str):
            saved = json.loads(saved)
        if not isinstance(saved, dict) or saved.get("sync_state") != "PUBLISHED":
            raise RuntimeError("Pool re-join link was not finalized")
    except Exception as exc:
        await _compensate(shopify, operation=operation, changed=changed, product_id=product_id,
                          variant_id=str(link["shopify_variant_gid"]), inventory_item_id=inventory_item_id,
                          location_id=location_id, publication_id=publication_id, live_count=live_count,
                          original_status=status, original_description=description,
                          original_price=remote_price, pool_sku=pool["sku"])
        logger.warning("SHOPIFY_POOL_REJOIN_FAILED inventory_id=%s product=%s type=%s",
                       inventory_id, product_id, type(exc).__name__)
        if isinstance(exc, (ShopifyApiError, RuntimeError)):
            raise _refuse(502, "POOL_REJOIN_SHOPIFY_FAILED", f"Shopify re-join failed: {type(exc).__name__}",
                          SHOPIFY_FAILED_REASON, retryable=True) from exc
        if isinstance(exc, asyncpg.PostgresError):
            raise _refuse(409, "POOL_CHANGED", "Pool changed before the re-join was saved",
                          BUSY_REASON, retryable=True) from exc
        raise

    logger.info("SHOPIFY_POOL_REJOINED inventory_id=%s product=%s quantity=%s reactivated=%s price_minor=%s",
                inventory_id, product_id, new_quantity, reactivate, new_price)
    return {
        "status": "PUBLISHED_TO_POOL",
        "rejoined": True,
        "link": saved,
        "pool": {
            "listing_key": pool["listing_key"],
            "sku": pool["sku"],
            "product_gid": product_id,
            "variant_gid": str(link["shopify_variant_gid"]),
            "quantity": new_quantity,
            "price_minor": new_price,
            "price_changed": new_price != remote_price,
            "reactivated": reactivate,
        },
    }


async def _compensate(
    shopify: Any,
    *,
    operation: str,
    changed: Mapping[str, bool],
    product_id: str,
    variant_id: str,
    inventory_item_id: str,
    location_id: str,
    publication_id: str,
    live_count: int,
    original_status: str,
    original_description: str,
    original_price: int,
    pool_sku: str,
) -> None:
    """Best-effort restore of the pooled listing; every step is attempted."""

    steps: list[tuple[str, Any]] = []
    if changed.get("status"):
        steps.append(("status", lambda: shopify.set_product_status(product_id=product_id, status=original_status)))
    if changed.get("published"):
        steps.append(("publication", lambda: shopify.unpublish_product(
            product_id=product_id, publication_id=publication_id)))
    if changed.get("quantity"):
        steps.append(("quantity", lambda: shopify.set_inventory_quantity(
            inventory_item_id=inventory_item_id, location_id=location_id, quantity=live_count,
            idempotency_key=f"{operation}:compensate-quantity", change_from_quantity=live_count + 1)))
    if changed.get("description"):
        steps.append(("description", lambda: shopify.update_product(
            product_id=product_id, product={"descriptionHtml": original_description})))
    if changed.get("price"):
        steps.append(("price", lambda: shopify.update_variant_pool_identity(
            product_id=product_id, variant_id=variant_id, price=_money(original_price), sku=pool_sku)))
    for name, step in steps:
        try:
            await step()
        except Exception:  # noqa: BLE001 - best effort, keep going
            logger.exception("Pool re-join compensation step %s failed for product %s", name, product_id)
