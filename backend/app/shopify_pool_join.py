"""Let a newly approved raw-card copy join the live Shopify offer for the same card.

Without this, every physical copy is published as its own Shopify product and
interchangeable copies only become one offer after an operator runs raw
pooling (Phase A/B). With Marketplace Connect auto-listing new Shopify products
on eBay, each such duplicate would also appear on eBay.

This path runs inside ``publish_inventory_to_shopify`` after the new copy's
own product has been verified as a DRAFT and its link saved as DRAFT, and
before anything is activated. When exactly one live Shopify offer already
exists for the same canonical card + language + condition at the same Store
Price, location and publication, the new copy:

* never becomes live on its own product (that draft is archived at quantity 0);
* raises the shared offer's quantity by one with a compare-and-set write;
* is linked to the shared variant through ``tcg.join_shopify_raw_pool_member``,
  which also moves an unpooled single-copy offer under the pooled listing key.

Ownership stays per physical copy: every Inventory ID keeps its own link row,
owner and allocation priority, so orders, refunds and settlement are unchanged.

Anything unusual falls back to the original single-copy publication (return
``None``) before any remote write, or is compensated and re-raised after one.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Mapping
from uuid import UUID, uuid4

import asyncpg
from fastapi import HTTPException

from .shopify_client import ShopifyAdminClient
from .shopify_copy_groups import copy_group_metafields
from .shopify_pooling import _clean, _key, _money, pooled_product_description_html, raw_pool_identity
from .shopify_published_pooling import _load_rows, evaluate_published_group

logger = logging.getLogger(__name__)

JOIN_FUNCTION_SIGNATURE = (
    "tcg.join_shopify_raw_pool_member("
    "uuid,uuid,integer,uuid,uuid,text,text,text,bigint,text,text,text,text,text,text,jsonb)"
)

# Phase B blockers that describe "this is not a Phase B merge" rather than a
# problem with a live member. A join target is by definition a single product,
# and its members may have been published by automation (no admin user).
_NOT_MEMBER_PROBLEMS = {
    "single physical copy",
    "already on one Shopify product",
    "Shopify link has no admin actor",
}


def new_copy_blockers(item: Mapping[str, Any], *, settings: Any) -> list[str]:
    """Why a copy about to be published can never join a raw pool."""

    blockers: list[str] = []
    if _clean(item.get("product_type")) != "CARD":
        blockers.append("non-card inventory")
    if _clean(item.get("grading_company")) or _clean(item.get("grade")):
        blockers.append("graded inventory")
    if item.get("identity_confirmed") is not True:
        blockers.append("identity not confirmed")
    if not _clean(item.get("language") or item.get("catalogue_language")):
        blockers.append("missing language")
    if not _clean(item.get("condition")):
        blockers.append("missing condition")
    if item.get("storage_location_id") is None:
        blockers.append("missing storage location")
    if item.get("store_price_minor") is None:
        blockers.append("missing store price")
    if not item.get("catalogue_id"):
        blockers.append("missing catalogue card")
    if not settings.shopify_location_gid or not settings.shopify_publication_gid:
        blockers.append("Shopify location/publication not configured")
    return blockers


def join_target(
    item: Mapping[str, Any],
    rows: list[dict[str, Any]],
    *,
    settings: Any,
) -> tuple[dict[str, Any] | None, list[str]]:
    """Return the single live offer the new copy can join, or why not."""

    if not rows:
        return None, ["no live offer for this card, language and condition"]

    blockers = [
        blocker
        for blocker in evaluate_published_group(rows)["blockers"]
        if blocker not in _NOT_MEMBER_PROBLEMS
    ]
    products = {_clean(row.get("shopify_product_gid")) for row in rows}
    variants = {_clean(row.get("shopify_variant_gid")) for row in rows}
    items = {_clean(row.get("shopify_inventory_item_gid")) for row in rows}
    if len(products) != 1 or len(variants) != 1 or len(items) != 1 or "" in products:
        blockers.append("live copies are split across several Shopify products")

    price = int(item["store_price_minor"])
    if any(row.get("store_price_minor") is None or int(row["store_price_minor"]) != price for row in rows):
        blockers.append("live offer has a different Store Price")
    if any(_clean(row.get("shopify_location_gid")) != _clean(settings.shopify_location_gid) for row in rows):
        blockers.append("live offer uses a different Shopify location")
    if any(_clean(row.get("shopify_publication_gid")) != _clean(settings.shopify_publication_gid) for row in rows):
        blockers.append("live offer uses a different Shopify publication")

    if blockers:
        return None, list(dict.fromkeys(blockers))

    first = rows[0]
    ordered = sorted(
        rows,
        key=lambda row: (
            int(row.get("allocation_priority") or 999999),
            str(row.get("linked_at") or ""),
            _clean(row.get("inventory_code")),
        ),
    )
    return {
        "product_gid": _clean(first["shopify_product_gid"]),
        "variant_gid": _clean(first["shopify_variant_gid"]),
        "inventory_item_gid": _clean(first["shopify_inventory_item_gid"]),
        "location_gid": _clean(first["shopify_location_gid"]),
        "publication_gid": _clean(first["shopify_publication_gid"]),
        "price_minor": price,
        "quantity": len(rows),
        "members": ordered,
    }, []


def _single_variant(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    variants = snapshot.get("variants")
    nodes = variants.get("nodes") if isinstance(variants, Mapping) else None
    if not isinstance(nodes, list) or len(nodes) != 1 or not isinstance(nodes[0], dict):
        raise RuntimeError("Shopify product must have exactly one variant")
    return nodes[0]


def anchor_snapshot_problems(
    snapshot: Mapping[str, Any],
    target: Mapping[str, Any],
) -> tuple[list[str], bool]:
    """Return (problems, retryable) for the live offer's current remote state."""

    problems: list[str] = []
    if str(snapshot.get("status") or "").upper() != "ACTIVE":
        problems.append("live offer is not ACTIVE")
    try:
        variant = _single_variant(snapshot)
    except RuntimeError:
        return ["live offer does not have exactly one variant"], False
    inventory_item = variant.get("inventoryItem")
    if not isinstance(inventory_item, Mapping):
        return ["live offer has no inventory item"], False
    if str(variant.get("id")) != str(target["variant_gid"]):
        problems.append("live offer variant changed")
    if str(inventory_item.get("id")) != str(target["inventory_item_gid"]):
        problems.append("live offer inventory item changed")
    if inventory_item.get("tracked") is not True:
        problems.append("live offer stock is not tracked")
    if str(variant.get("inventoryPolicy") or "").upper() != "DENY":
        problems.append("live offer allows overselling")
    if str(variant.get("price") or "") != _money(int(target["price_minor"])):
        problems.append("live offer price drifted")
    if problems:
        return problems, False
    if int(variant.get("inventoryQuantity") or 0) != int(target["quantity"]):
        # A checkout may be holding a unit; the next sync retries.
        return ["live offer quantity does not match its live copies"], True
    return [], False


async def join_existing_raw_pool(
    connection: asyncpg.Connection,
    shopify: ShopifyAdminClient,
    *,
    settings: Any,
    item: Mapping[str, Any],
    inventory_id: UUID,
    owner_id: UUID,
    actor_user_id: UUID | None,
    automation_event_id: UUID | None,
    request_id: str,
    draft_product_id: str,
    draft_inventory_item_id: str,
) -> dict[str, Any] | None:
    """Join the live offer for this card, or return ``None`` to publish alone."""

    if not getattr(settings, "shopify_join_existing_pool_enabled", False):
        return None
    if new_copy_blockers(item, settings=settings):
        return None
    if not await connection.fetchval(
        "select to_regprocedure($1) is not null",
        JOIN_FUNCTION_SIGNATURE,
    ):
        logger.warning("Raw pool join is enabled but %s is not installed", JOIN_FUNCTION_SIGNATURE)
        return None

    pool = raw_pool_identity(item)
    listing_key = pool["listing_key"]
    target_sku = pool["sku"]

    locked = await connection.fetchval(
        "select pg_try_advisory_lock(hashtextextended($1,0))",
        listing_key,
    )
    if not locked:
        raise HTTPException(
            status_code=503,
            detail={
                "message": "The live Shopify offer for this card is being updated",
                "retryable": True,
            },
        )

    try:
        rows = await _load_rows(
            connection,
            shop_domain=str(settings.shopify_shop_domain),
            catalogue_id=UUID(str(item["catalogue_id"])),
            language_key=_key(item.get("language") or item.get("catalogue_language")),
            condition_key=_key(item.get("condition")),
        )
        rows = [row for row in rows if str(row["inventory_id"]) != str(inventory_id)]
        target, reasons = join_target(item, rows, settings=settings)
        if target is None:
            if rows:
                logger.info(
                    "Inventory %s publishes as its own offer: %s",
                    inventory_id,
                    "; ".join(reasons),
                )
            return None

        anchor_id = str(target["product_gid"])
        anchor = await shopify.get_product_snapshot(anchor_id)
        problems, retryable = anchor_snapshot_problems(anchor, target)
        if problems and retryable:
            raise HTTPException(
                status_code=503,
                detail={"message": "; ".join(problems), "retryable": True},
            )
        if problems:
            logger.warning(
                "Inventory %s publishes as its own offer; live offer %s: %s",
                inventory_id,
                anchor_id,
                "; ".join(problems),
            )
            return None
        if not await shopify.product_published_on_publication(
            product_id=anchor_id,
            publication_id=str(target["publication_gid"]),
        ):
            logger.warning("Live offer %s is not on the configured publication", anchor_id)
            return None

        anchor_variant = _single_variant(anchor)
        current_sku = str((anchor_variant.get("inventoryItem") or {}).get("sku") or "")
        current_description = str(anchor.get("descriptionHtml") or "")
        try:
            pooled_description = pooled_product_description_html(current_description)
        except ValueError as exc:
            logger.warning("Live offer %s description cannot be pooled: %s", anchor_id, exc)
            return None

        quantity = int(target["quantity"])
        new_quantity = quantity + 1
        price = _money(int(target["price_minor"]))
        operation = f"publish-join:{pool['fingerprint'][:16]}:{uuid4().hex[:10]}"
        location_id = str(target["location_gid"])
        changed: dict[str, bool] = {
            "draft": False,
            "description": False,
            "sku": False,
            "quantity": False,
        }

        try:
            # 1. The new copy's own product can never go live.
            await shopify.set_inventory_quantity(
                inventory_item_id=draft_inventory_item_id,
                location_id=str(settings.shopify_location_gid),
                quantity=0,
                idempotency_key=f"{operation}:draft-zero",
            )
            changed["draft"] = True
            await shopify.set_product_status(product_id=draft_product_id, status="ARCHIVED")

            # 2. The live offer presents pooled copy and the pooled SKU.
            if _clean(current_description) != _clean(pooled_description):
                await shopify.update_product(
                    product_id=anchor_id,
                    product={"descriptionHtml": pooled_description},
                )
                changed["description"] = True
            if current_sku != target_sku:
                await shopify.update_variant_pool_identity(
                    product_id=anchor_id,
                    variant_id=str(target["variant_gid"]),
                    price=price,
                    sku=target_sku,
                )
                changed["sku"] = True

            # 3. One more unit, only if nobody changed stock meanwhile.
            await shopify.set_inventory_quantity(
                inventory_item_id=str(target["inventory_item_gid"]),
                location_id=location_id,
                quantity=new_quantity,
                idempotency_key=f"{operation}:anchor",
                change_from_quantity=quantity,
            )
            changed["quantity"] = True
            await shopify.set_product_metafields(
                product_id=anchor_id,
                metafields=copy_group_metafields(
                    catalogue_id=UUID(str(item["catalogue_id"])),
                    handles=[str(anchor.get("handle") or "")],
                    total_count=new_quantity,
                ),
            )

            # 4. Read back before touching the database.
            verified = await shopify.get_product_snapshot(anchor_id)
            verified_variant = _single_variant(verified)
            verified_item = verified_variant.get("inventoryItem") or {}
            if str(verified.get("status") or "").upper() != "ACTIVE":
                raise RuntimeError("Live offer is not ACTIVE after the join")
            if str(verified_item.get("sku") or "") != target_sku:
                raise RuntimeError("Pooled SKU did not persist on the live offer")
            if int(verified_variant.get("inventoryQuantity") or 0) != new_quantity:
                raise RuntimeError("Live offer quantity did not persist")
            retired = await shopify.get_product_snapshot(draft_product_id)
            if str(retired.get("status") or "").upper() != "ARCHIVED":
                raise RuntimeError("The new copy's own Shopify product was not archived")
            if int(_single_variant(retired).get("inventoryQuantity") or 0) != 0:
                raise RuntimeError("The new copy's own Shopify product kept sellable stock")

            members = [
                {"link_id": str(row["link_id"]), "version": int(row["link_version"])}
                for row in target["members"]
            ]
            async with connection.transaction():
                link = await connection.fetchval(
                    """
                    select tcg.join_shopify_raw_pool_member(
                        $1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16::jsonb
                    )
                    """,
                    inventory_id,
                    owner_id,
                    int(item["version"]),
                    actor_user_id,
                    automation_event_id,
                    request_id,
                    listing_key,
                    target_sku,
                    int(target["price_minor"]),
                    str(settings.shopify_shop_domain),
                    anchor_id,
                    str(target["variant_gid"]),
                    str(target["inventory_item_gid"]),
                    location_id,
                    str(target["publication_gid"]),
                    json.dumps(members),
                )
            if isinstance(link, str):
                link = json.loads(link)
            if not isinstance(link, dict) or link.get("sync_state") != "PUBLISHED":
                raise RuntimeError("Pool join link was not finalized")
        except Exception:
            await _compensate(
                shopify,
                operation=operation,
                changed=changed,
                anchor_id=anchor_id,
                target=target,
                original_description=current_description,
                original_sku=current_sku,
                price=price,
                quantity=quantity,
                draft_product_id=draft_product_id,
            )
            raise

        return {
            "status": "PUBLISHED_TO_POOL",
            "link": link,
            "pool": {
                "listing_key": listing_key,
                "sku": target_sku,
                "product_gid": anchor_id,
                "variant_gid": str(target["variant_gid"]),
                "quantity": new_quantity,
                "archived_draft_product_gid": draft_product_id,
            },
        }
    finally:
        await connection.fetchval(
            "select pg_advisory_unlock(hashtextextended($1,0))",
            listing_key,
        )


async def _compensate(
    shopify: ShopifyAdminClient,
    *,
    operation: str,
    changed: Mapping[str, bool],
    anchor_id: str,
    target: Mapping[str, Any],
    original_description: str,
    original_sku: str,
    price: str,
    quantity: int,
    draft_product_id: str,
) -> None:
    """Best-effort restore of the live offer; the new copy stays unpublished."""

    steps: list[tuple[str, Any]] = []
    if changed.get("quantity"):
        steps.append((
            "quantity",
            lambda: shopify.set_inventory_quantity(
                inventory_item_id=str(target["inventory_item_gid"]),
                location_id=str(target["location_gid"]),
                quantity=quantity,
                idempotency_key=f"{operation}:compensate-quantity",
                change_from_quantity=quantity + 1,
            ),
        ))
    if changed.get("sku"):
        steps.append((
            "sku",
            lambda: shopify.update_variant_pool_identity(
                product_id=anchor_id,
                variant_id=str(target["variant_gid"]),
                price=price,
                sku=original_sku,
            ),
        ))
    if changed.get("description"):
        steps.append((
            "description",
            lambda: shopify.update_product(
                product_id=anchor_id,
                product={"descriptionHtml": original_description},
            ),
        ))
    if changed.get("draft"):
        # Back to an unpublished draft so a later sync can retry from scratch.
        steps.append((
            "draft",
            lambda: shopify.set_product_status(product_id=draft_product_id, status="DRAFT"),
        ))
    for name, step in steps:
        try:
            await step()
        except Exception:  # best effort: every step is attempted
            logger.exception(
                "Raw pool join compensation step %s failed for live offer %s",
                name,
                anchor_id,
            )
