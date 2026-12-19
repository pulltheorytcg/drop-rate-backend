from __future__ import annotations

from contextlib import AsyncExitStack
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
import asyncio
import logging
from typing import Annotated, Any, Mapping
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field

from . import english_display
from .listing_names import LIBRARY_COLUMN, legacy as legacy_listing_names
from .action_required import upsert_action_required
from .funds_release import release_keys
from .auth import AuthenticatedUser, require_user
from .brands import brand_for_game
from .db import user_connection
from .finance import allocate_minor
from .language import clean_language
from .media_resolver import (
    DEFAULT_PHYSICAL_PHOTO_THRESHOLD_MINOR,
    FIRST_PARTY_CAPTURE,
    OFFICIAL_GRADER_PHOTO,
    STOREFRONT_ALLOWED,
    physical_photo_policy,
    resolve_media,
    resolve_storefront_media,
)
from .ownership import current_owner as _owner
from .postage_profiles import PACKAGING_STANDARDS
from .settings import get_settings
from .seller_inventory_policy import seller_held_consignment
from .shopify_net_postage_policy import classify_shopify_shipping
from .whatnot_shopify_channel import (
    channel_for_order,
    channel_ready,
    hold_order_origin,
    origin_hold_code,
    reverse_fees_after_refund as reverse_whatnot_fees_after_refund,
)
from .shopify_completeness import (
    build_shopify_product_plan,
    media_completeness,
    product_completeness,
    legacy_product_handle,
    product_create_input,
    product_handle,
    product_title,
    verify_remote_product,
)
from .shopify_client import ShopifyAdminClient, ShopifyApiError, ShopifyFileNotFound
from .shopify_copy_groups import sync_shopify_copy_group_metadata
from .shopify_google_channel import google_withhold_reason, sync_google_channel
from .shopify_whatnot_channel import sync_whatnot_channel
from .shopify_pool_join import join_existing_raw_pool
from .shopify_pool_rejoin import (
    POOL_PRODUCT_MISSING,
    is_archived_pool_link,
    rejoin_archived_pool_member,
    relink_function_installed,
)


logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/shopify", tags=["shopify"])


class ShopifyProcessingError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class TestSyncRequest(BaseModel):
    version: int = Field(ge=1)


class ShippingProfileCreate(BaseModel):
    profile_key: str = Field(pattern="^[A-Z][A-Z0-9_]{1,63}$")
    label: str = Field(min_length=1, max_length=120)
    weight_value: float = Field(gt=0, le=100000)
    weight_unit: str = Field(pattern="^(GRAMS|KILOGRAMS|OUNCES|POUNDS)$")
    shipping_package_gid: str | None = Field(default=None, max_length=255)
    package_length_mm: float | None = Field(default=None, gt=0, le=10000)
    package_width_mm: float | None = Field(default=None, gt=0, le=10000)
    package_height_mm: float | None = Field(default=None, gt=0, le=10000)
    empty_package_weight_grams: float | None = Field(
        default=None,
        gt=0,
        le=100000,
    )
    carrier: str | None = Field(default=None, max_length=120)
    service_name: str | None = Field(default=None, max_length=120)
    notes: str = Field(default="", max_length=1000)


class ShippingProfilePatch(BaseModel):
    version: int = Field(ge=1)
    label: str | None = Field(default=None, min_length=1, max_length=120)
    weight_value: float | None = Field(default=None, gt=0, le=100000)
    weight_unit: str | None = Field(
        default=None,
        pattern="^(GRAMS|KILOGRAMS|OUNCES|POUNDS)$",
    )
    shipping_package_gid: str | None = Field(default=None, max_length=255)
    package_length_mm: float | None = Field(default=None, gt=0, le=10000)
    package_width_mm: float | None = Field(default=None, gt=0, le=10000)
    package_height_mm: float | None = Field(default=None, gt=0, le=10000)
    empty_package_weight_grams: float | None = Field(
        default=None,
        gt=0,
        le=100000,
    )
    carrier: str | None = Field(default=None, max_length=120)
    service_name: str | None = Field(default=None, max_length=120)
    active: bool | None = None
    notes: str | None = Field(default=None, max_length=1000)


class FulfilmentCostComponentUpsert(BaseModel):
    version: int | None = Field(default=None, ge=1)
    label: str = Field(min_length=1, max_length=120)
    quantity: Decimal = Field(default=Decimal("1"), gt=0, le=10000)
    unit_cost_gbp: Decimal = Field(ge=0, max_digits=12, decimal_places=2)
    notes: str = Field(default="", max_length=1000)


class MediaAssetCreate(BaseModel):
    catalogue_id: UUID | None = None
    inventory_id: UUID | None = None
    side: str = Field(pattern="^(FRONT|BACK|OTHER)$")
    source_type: str = Field(
        pattern="^(FOUNDER_UPLOAD|CONSIGNOR_UPLOAD|LICENSED_PROVIDER|OFFICIAL_PROVIDER)$"
    )
    rights_tier: str = Field(
        pattern="^(STOREFRONT_ALLOWED|MARKETPLACE_NATIVE_ONLY|INTERNAL_REFERENCE_ONLY|FIRST_PARTY_CAPTURE)$"
    )
    source_provider: str | None = Field(default=None, max_length=200)
    provider_asset_id: str | None = Field(default=None, max_length=500)
    source_reference: str = Field(min_length=1, max_length=1000)
    public_source_url: str | None = Field(default=None, max_length=4000)
    permission_evidence_url: str | None = Field(default=None, max_length=4000)
    media_language: str | None = Field(default=None, max_length=80)
    media_variant: str | None = Field(default=None, max_length=200)
    capture_context: str | None = Field(
        default=None,
        pattern="^(RAW_UNSLEEVED|PENNY_SLEEVE|TOP_LOADER|GRADED_SLAB|SEALED_PRODUCT)$",
    )
    rights_basis: str | None = Field(default=None, max_length=1000)
    alt_text: str = Field(default="", max_length=500)


class MediaAssetApprove(BaseModel):
    version: int = Field(ge=1)
    rights_basis: str = Field(min_length=1, max_length=1000)
    alt_text: str = Field(min_length=1, max_length=500)


class MediaAssetRevoke(BaseModel):
    version: int = Field(ge=1)
    reason: str = Field(min_length=1, max_length=1000)


class MediaAssetSourceStatus(BaseModel):
    version: int = Field(ge=1)
    status: str = Field(pattern="^(ACTIVE|DEAD)$")
    note: str = Field(min_length=1, max_length=1000)


class MediaAssetSync(BaseModel):
    version: int = Field(ge=1)


class MediaUploadTargetRequest(BaseModel):
    filename: str = Field(min_length=1, max_length=255)
    mime_type: str = Field(pattern=r"^image/(jpeg|png|webp)$")
    file_size: int = Field(ge=1, le=20 * 1024 * 1024)


def _client() -> ShopifyAdminClient:
    settings = get_settings()
    if (
        not settings.shopify_shop_domain
        or not settings.shopify_client_id
        or not settings.shopify_client_secret
    ):
        raise HTTPException(status_code=409, detail="Shopify is not configured")
    return ShopifyAdminClient(
        shop_domain=settings.shopify_shop_domain,
        client_id=settings.shopify_client_id,
        client_secret=settings.shopify_client_secret,
        api_version=settings.shopify_api_version,
    )


def _money(minor: int) -> str:
    return f"{Decimal(minor) / Decimal(100):.2f}"


ORPHAN_DRAFT_CHECK_LIMIT = 5


async def _discard_orphan_shopify_drafts(
    pool: Any,
    inventory_ids: list[str],
    *,
    owner_id: UUID,
    actor_user_id: UUID,
    request_id: str,
) -> list[dict[str, Any]]:
    """Delete a Shopify DRAFT a failed publish left behind with no link row.

    A publish creates the remote draft before its link row commits; if the
    request dies in between, the product exists at Shopify but Drop Rate has
    no record of it. A later publish adopts it by handle, but a card taken out
    of sale never would. Fail closed at every step: delete only when, under the
    same advisory lock publication holds, Drop Rate has no link row for the
    item and the remote product found by the item's deterministic handle is a
    DRAFT whose ``drop_rate.inventory_id`` metafield is this item's code.
    Never raises: the card is already off sale, so a skipped check is logged
    and reported, not turned into a failed Stop selling.
    """

    if not inventory_ids or len(inventory_ids) > ORPHAN_DRAFT_CHECK_LIMIT:
        return []
    try:
        client = _client()
    except HTTPException:
        return []  # Shopify not configured: there can be no remote draft to check.

    results: list[dict[str, Any]] = []
    for inventory_id in inventory_ids:
        lock_key = f"shopify-publication:{inventory_id}"
        try:
            async with pool.acquire() as lock_connection:
                if not await lock_connection.fetchval(
                        "select pg_try_advisory_lock(hashtextextended($1,0))", lock_key):
                    results.append({"inventory_id": str(inventory_id), "status": "ORPHAN_CHECK_SKIPPED",
                                    "reason": "PUBLICATION_IN_PROGRESS"})
                    continue
                try:
                    result = await _discard_one_orphan_draft(
                        pool, client, UUID(str(inventory_id)), owner_id=owner_id,
                        actor_user_id=actor_user_id, request_id=request_id)
                finally:
                    await lock_connection.fetchval(
                        "select pg_advisory_unlock(hashtextextended($1,0))", lock_key)
        except (ShopifyApiError, asyncpg.PostgresError) as exc:
            logger.warning("SHOPIFY_ORPHAN_DRAFT_CHECK_FAILED inventory_id=%s type=%s",
                           inventory_id, type(exc).__name__)
            result = {"inventory_id": str(inventory_id), "status": "ORPHAN_CHECK_FAILED", "retryable": True}
        if result is not None:
            results.append(result)
    return results


async def _discard_one_orphan_draft(
    pool: Any,
    client: Any,
    inventory_id: UUID,
    *,
    owner_id: UUID,
    actor_user_id: UUID,
    request_id: str,
) -> dict[str, Any] | None:
    async with user_connection(pool, actor_user_id, request_id) as connection:
        row = await connection.fetchrow(
            """
            select i.inventory_code, i.language, i.condition, i.grading_company, i.grade,
                   i.seal_status, p.product_type, p.game, p.name, p.set_name, p.card_number,
                   p.variant, p.language as catalogue_language, """ + LIBRARY_COLUMN + """
            from tcg.inventory_items i
            left join tcg.catalogue_products p on p.id=i.catalogue_id
            where i.id=$1 and i.owner_id=$2
              and not exists(select 1 from tcg.shopify_inventory_links l where l.inventory_id=i.id)
            """,
            inventory_id,
            owner_id,
        )
    inventory_code = row["inventory_code"] if row is not None else None
    if not inventory_code:
        return None  # unknown item, or Drop Rate already tracks its Shopify product
    # A draft made since Plan 30 carries the readable address; older ones the code address.
    remote, handle = None, _handle(str(inventory_code))
    for candidate in dict.fromkeys((product_handle(dict(row)), product_handle(legacy_listing_names(dict(row))), handle)):
        remote = await client.find_product_by_handle(candidate)
        if remote is not None:
            handle = candidate
            break
    if remote is None:
        return None
    metafield = remote.get("metafield")
    remote_code = metafield.get("value") if isinstance(metafield, dict) else None
    product_id = str(remote.get("id") or "")
    if remote.get("status") != "DRAFT" or remote_code != inventory_code or not product_id:
        logger.warning("SHOPIFY_ORPHAN_DRAFT_KEPT inventory_id=%s reason=NOT_AN_OWNED_DRAFT", inventory_id)
        return {"inventory_id": str(inventory_id), "status": "ORPHAN_CHECK_SKIPPED",
                "reason": "REMOTE_PRODUCT_NOT_AN_OWNED_DRAFT"}
    await client.delete_product(product_id=product_id)
    if await client.find_product_by_handle(handle) is not None:
        raise ShopifyApiError("Shopify orphan draft delete could not be verified")
    async with user_connection(pool, actor_user_id, request_id) as connection:
        # tcg_api may not insert into tcg.audit_events; this SECURITY DEFINER
        # writer takes the actor from the session and checks the owner itself.
        await connection.execute(
            "select tcg.record_shopify_orphan_draft_deleted_audit($1,$2,$3::jsonb)",
            str(request_id),
            inventory_id,
            json.dumps({"shopify_product_gid": product_id, "handle": handle, "status": "DRAFT"}),
        )
    logger.info("SHOPIFY_ORPHAN_DRAFT_DELETED inventory_id=%s product=%s", inventory_id, product_id)
    return {"inventory_id": str(inventory_id), "status": "ORPHAN_DRAFT_DELETED", "retryable": False}


async def withdraw_shopify_for_inventory(
    pool: Any,
    inventory_ids: list[str],
    *,
    owner_id: UUID,
    actor_user_id: UUID,
    request_id: str,
    reason: str,
) -> list[dict[str, Any]]:
    """Fail closed and verify Shopify is no longer selling exact inventory."""

    if not inventory_ids:
        return []

    async with user_connection(pool, actor_user_id, request_id) as connection:
        rows = await connection.fetch(
            """
            select
                id,inventory_id,owner_id,sync_state,version,
                listing_key,shopify_product_gid,shopify_variant_gid,
                shopify_inventory_item_gid,shopify_location_gid
            from tcg.shopify_inventory_links
            where owner_id=$1
              and inventory_id=any($2::uuid[])
              and not test_mode
              and sync_state in ('DRAFT','PUBLISHED','ERROR')
            order by linked_at,id
            """,
            owner_id,
            inventory_ids,
        )
    if not rows:
        return await _discard_orphan_shopify_drafts(
            pool, inventory_ids, owner_id=owner_id, actor_user_id=actor_user_id, request_id=request_id)

    try:
        client = _client()
    except HTTPException as exc:
        detail = str(exc.detail)
        results: list[dict[str, Any]] = []
        async with user_connection(pool, actor_user_id, request_id) as connection:
            for row in rows:
                await connection.execute(
                    """
                    update tcg.shopify_inventory_links
                    set sync_state='ERROR',version=version+1,
                        last_synced_at=clock_timestamp()
                    where id=$1 and owner_id=$2
                      and sync_state in ('DRAFT','PUBLISHED','ERROR')
                    """,
                    row["id"],
                    owner_id,
                )
                results.append({
                    "inventory_id": str(row["inventory_id"]),
                    "status": "ERROR",
                    "detail": detail,
                    "retryable": False,
                })
        return results

    results: list[dict[str, Any]] = []
    for row in rows:
        try:
            async with user_connection(pool, actor_user_id, request_id) as connection:
                target = await connection.fetchval(
                    "select tcg.shopify_personal_withdrawal_target($1,$2)", row["id"], owner_id)
            target_quantity = int(target["quantity"])
            target_status = target["status"]
            await client.set_inventory_quantity(
                inventory_item_id=str(row["shopify_inventory_item_gid"]),
                location_id=str(row["shopify_location_gid"]),
                quantity=target_quantity,
                idempotency_key=(
                    f"withdraw-{reason.casefold()}-{row['inventory_id']}-{row['version']}-{target_quantity}"
                ),
            )
            await client.set_product_status(
                product_id=str(row["shopify_product_gid"]),
                status=target_status,
            )
            snapshot = await client.get_product_snapshot(
                str(row["shopify_product_gid"])
            )
            variants = snapshot.get("variants", {}).get("nodes", [])
            exact = [variant for variant in variants if isinstance(variant, dict)
                     and variant.get("id") == row["shopify_variant_gid"]]
            quantity = exact[0].get("inventoryQuantity") if len(exact) == 1 else None
            if snapshot.get("status") != target_status or quantity != target_quantity:
                raise ShopifyApiError(
                    "Shopify inventory withdrawal could not be verified"
                )
        except ShopifyApiError as exc:
            logger.warning("Shopify personal withdrawal failed: %s", str(exc))
            async with user_connection(pool, actor_user_id, request_id) as connection:
                await connection.execute(
                    """
                    update tcg.shopify_inventory_links
                    set sync_state='ERROR',version=version+1,
                        last_synced_at=clock_timestamp()
                    where id=$1 and owner_id=$2
                      and sync_state in ('DRAFT','PUBLISHED','ERROR')
                    """,
                    row["id"],
                    owner_id,
                )
            results.append({
                "inventory_id": str(row["inventory_id"]),
                "status": "ERROR",
                "detail": str(exc),
                "retryable": bool(exc.retryable),
            })
            continue

        async with user_connection(pool, actor_user_id, request_id) as connection:
            updated = await connection.fetchrow(
                """
                update tcg.shopify_inventory_links
                set sync_state='ARCHIVED',version=version+1,
                    last_synced_at=clock_timestamp()
                where id=$1 and owner_id=$2
                  and sync_state in ('DRAFT','PUBLISHED','ERROR')
                returning id,inventory_id,sync_state,version
                """,
                row["id"],
                owner_id,
            )
        if updated is None:
            results.append({
                "inventory_id": str(row["inventory_id"]),
                "status": "STALE",
                "detail": "Shopify link changed while inventory was being withdrawn",
                "retryable": True,
            })
            continue
        results.append({
            "inventory_id": str(updated["inventory_id"]),
            "status": "ARCHIVED",
            "reason": reason,
            "retryable": False,
        })
    return results


def _minor(value: object, *, field: str) -> int:
    try:
        amount = Decimal(str(value or "0"))
    except InvalidOperation as exc:
        raise ShopifyProcessingError("INVALID_MONEY", f"Invalid Shopify {field}") from exc
    if amount < 0:
        raise ShopifyProcessingError("INVALID_MONEY", f"Negative Shopify {field}")
    return int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _refund_shipping_minor(payload: dict[str, Any]) -> int:
    lines = payload.get("refund_shipping_lines")
    if lines is None:
        return 0
    if not isinstance(lines, list):
        raise ShopifyProcessingError(
            "INVALID_REFUND_SHIPPING",
            "Shopify refund shipping lines are invalid",
        )

    total = 0
    for line in lines:
        if not isinstance(line, dict):
            raise ShopifyProcessingError(
                "INVALID_REFUND_SHIPPING",
                "Shopify refund shipping line is invalid",
            )
        amount_set = line.get("subtotal_amount_set")
        if not isinstance(amount_set, dict):
            raise ShopifyProcessingError(
                "INVALID_REFUND_SHIPPING",
                "Shopify refund shipping amount is missing",
            )
        shop_money = amount_set.get("shop_money")
        if not isinstance(shop_money, dict):
            raise ShopifyProcessingError(
                "INVALID_REFUND_SHIPPING",
                "Shopify refund shipping shop money is missing",
            )
        currency = str(shop_money.get("currency_code") or "").upper()
        if currency != "GBP":
            raise ShopifyProcessingError(
                "SHIPPING_REFUND_CURRENCY_MISMATCH",
                "Shopify shipping refund currency is not GBP",
            )
        total += _minor(shop_money.get("amount"), field="shipping refund")
    return total


def _parse_time(value: object) -> datetime:
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                return parsed
        except ValueError:
            pass
    return datetime.now(timezone.utc)


def _variant_gid(value: object) -> str:
    text = str(value or "").strip()
    if not text:
        raise ShopifyProcessingError("MISSING_VARIANT", "Shopify line item has no variant ID")
    if text.startswith("gid://shopify/ProductVariant/"):
        return text
    if not text.isdigit():
        raise ShopifyProcessingError("INVALID_VARIANT", "Shopify variant ID is invalid")
    return f"gid://shopify/ProductVariant/{text}"


def _product_gid_matches(gid: str, value: object) -> bool:
    text = str(value or "").strip()
    return bool(text) and gid.rsplit("/", 1)[-1] == text


def _title(item: asyncpg.Record) -> str:
    return product_title(item)


def _handle(inventory_code: str) -> str:
    """The pre-Plan-30 address (``drop-rate-inv-<hex>``), still used to find old listings."""
    return legacy_product_handle(inventory_code)


async def find_remote_listing(
    shopify: Any,
    *,
    item: Any,
    existing_product_gid: str | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """Find an item's Shopify product: readable address, old address, then the linked id.

    Plan 30 (12 Dec 2026) moved listings from ``drop-rate-inv-<hex>`` to a
    readable address. A product may carry either until it is re-synced, and a
    renamed product is no longer found by its old address (Shopify redirects
    the storefront URL, not an Admin search), so the stored link's product id
    is the last resort. Returns the product (or ``None``) and the readable
    handle the product should carry. Every caller still checks the product's
    ``drop_rate.inventory_id`` before using it.
    """

    handle = product_handle(item)
    # 15 Dec 2026: a product made before the English-name rule carries the address the old rule built.
    old_rule = product_handle(legacy_listing_names(item))
    for candidate in dict.fromkeys((handle, old_rule, _handle(str(item["inventory_code"])))):
        remote = await shopify.find_product_by_handle(candidate)
        if remote is not None:
            return remote, handle
    if existing_product_gid:
        remote = await shopify.find_product_by_id(str(existing_product_gid))
        if remote is not None:
            return remote, handle
    return None, handle


def _test_sync_missing(
    item: Any,
    *,
    physical_photo_threshold_minor: int = DEFAULT_PHYSICAL_PHOTO_THRESHOLD_MINOR,
) -> list[str]:
    missing: list[str] = []
    if str(item.get("sale_intent") or "FOR_SALE") != "FOR_SALE":
        missing.append("FOR_SALE intent")
    if item["status"] != "APPROVED":
        missing.append("APPROVED status")
    if not item["identity_confirmed"]:
        missing.append("identity confirmation")
    if item["product_type"] == "CARD":
        is_graded = bool(
            str(item["grading_company"] or "").strip()
            and str(item["grade"] or "").strip()
        )
        review_status = str(item.get("condition_review_status") or "")
        policy = physical_photo_policy(
            item,
            threshold_minor=physical_photo_threshold_minor,
        )
        if is_graded:
            if review_status != "VERIFIED_GRADED":
                missing.append("graded slab verification")
        else:
            if str(item["condition"] or "").strip() != "Near Mint":
                missing.append("Near Mint condition")
            if (
                policy["physicalPhotosRequired"]
                and review_status != "VERIFIED_NEAR_MINT"
            ):
                missing.append("photo-backed Near Mint verification")
        # "Unknown" is a placeholder, not a language: it must not reach a
        # storefront title or tag as if it were verified.
        if str(item["language"] or item["catalogue_language"] or "").strip().casefold() in {"", "unknown"}:
            missing.append("card language")
    elif item["product_type"] == "COMIC":
        # A comic is not sealed TCG stock. Its issue and edition must be
        # explicit; the founder still confirms identity and physical media.
        if not str(item.get("card_number") or "").strip():
            missing.append("comic issue / volume number")
        if not str(item.get("variant") or "").strip():
            missing.append("comic printing / cover variant")
        if not (str(item.get("condition") or "").strip() or
                (str(item.get("grading_company") or "").strip() and
                 str(item.get("grade") or "").strip())):
            missing.append("comic condition / grade")
        if not (item.get("language") or item.get("catalogue_language")):
            missing.append("comic language")
    elif item["seal_status"] is None:
        missing.append("seal status")

    if item["store_price_minor"] is None:
        missing.append("store price")
    if item["storage_location_id"] is None and not seller_held_consignment(item):
        missing.append("registered storage location")
    elif item["storage_location_id"] is not None and (
        item["registered_location_id"] is None
        or not item["registered_location_active"]
    ):
        missing.append("active storage location")
    return missing

def _media_assets_for_item(
    item: Mapping[str, Any],
    assets: list[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    inventory_id = str(item.get("id") or "")
    catalogue_id = str(item.get("catalogue_id") or "")
    selected: list[Mapping[str, Any]] = []
    for asset in assets:
        scope = str(asset.get("scope") or "")
        if scope == "INVENTORY_ITEM" and str(asset.get("inventory_id") or "") == inventory_id:
            selected.append(asset)
        elif scope in {"CANONICAL_CARD", "CANONICAL_PRODUCT"} and str(asset.get("catalogue_id") or "") == catalogue_id:
            selected.append(asset)
    return selected


def _build_media_intake_queue(
    items: list[Mapping[str, Any]],
    assets: list[Mapping[str, Any]],
    *,
    physical_photo_threshold_minor: int = DEFAULT_PHYSICAL_PHOTO_THRESHOLD_MINOR,
) -> dict[str, Any]:
    """Build a capture queue only for inventory whose policy requires physical proof."""

    captured_inventory: dict[str, set[tuple[str, str]]] = {}
    ready_inventory: dict[str, set[tuple[str, str]]] = {}

    for asset in assets:
        if str(asset.get("approval_status") or "") != "APPROVED":
            continue
        if str(asset.get("rights_status") or "") != "VERIFIED":
            continue
        if str(asset.get("source_status") or "ACTIVE") != "ACTIVE":
            continue
        if str(asset.get("rights_tier") or "") != FIRST_PARTY_CAPTURE:
            continue
        if str(asset.get("scope") or "") != "INVENTORY_ITEM":
            continue
        status = str(asset.get("shopify_file_status") or "")
        if status == "FAILED":
            continue
        side = str(asset.get("side") or "")
        if side not in {"FRONT", "BACK", "OTHER"}:
            continue
        key = str(asset.get("inventory_id") or "")
        if not key:
            continue
        context = str(asset.get("capture_context") or "").strip()
        captured_inventory.setdefault(key, set()).add((side, context))
        if status == "READY":
            ready_inventory.setdefault(key, set()).add((side, context))

    queue: list[dict[str, Any]] = []
    raw_pending = 0
    graded_pending = 0
    sealed_pending = 0
    comic_pending = 0

    for source in items:
        item = dict(source)
        policy = physical_photo_policy(
            item,
            threshold_minor=physical_photo_threshold_minor,
        )
        if not policy["physicalPhotosRequired"]:
            continue

        inventory_id = str(item.get("id") or "")
        catalogue_id = str(item.get("catalogue_id") or "")
        if not inventory_id or not catalogue_id:
            continue

        product_type = str(item.get("product_type") or "").strip().upper()
        is_sealed = product_type in {"SEALED", "COLLECTION"}
        grading_company = str(item.get("grading_company") or "").strip()
        grade = str(item.get("grade") or "").strip()
        is_graded = bool(grading_company and grade) and not is_sealed
        captured_records = captured_inventory.get(inventory_id, set())
        ready_records = ready_inventory.get(inventory_id, set())
        required_sides = list(policy.get("requiredSides") or ["FRONT", "BACK"])
        valid_contexts = (
            {"SEALED_PRODUCT"}
            if is_sealed
            else {"GRADED_SLAB"}
            if is_graded
            else {"RAW_UNSLEEVED", "PENNY_SLEEVE", "TOP_LOADER"}
        )
        captured = {
            side for side, context in captured_records if context in valid_contexts
        }
        ready = {
            side for side, context in ready_records if context in valid_contexts
        }
        missing = [side for side in required_sides if side not in captured]
        if not missing:
            continue

        if product_type == "COMIC":
            comic_pending += 1
        elif is_sealed:
            sealed_pending += 1
        elif is_graded:
            graded_pending += 1
        else:
            raw_pending += 1

        capture_options = (
            ["SEALED_PRODUCT"]
            if is_sealed
            else ["GRADED_SLAB"]
            if is_graded
            else ["RAW_UNSLEEVED", "PENNY_SLEEVE", "TOP_LOADER"]
        )
        capture_hint = (
            "SEALED_PRODUCT"
            if is_sealed
            else "GRADED_SLAB"
            if is_graded
            else None
        )

        queue.append({
            "catalogue_id": catalogue_id,
            "product_type": product_type,
            "game": item.get("game"),
            "name": item.get("name"),
            "set_name": item.get("set_name"),
            "card_number": item.get("card_number"),
            "variant": item.get("variant"),
            "language": item.get("language") or item.get("catalogue_language"),
            "queue_key": f"INVENTORY_ITEM:{inventory_id}",
            "required_scope": "INVENTORY_ITEM",
            "inventory_id": inventory_id,
            "inventory_code": item.get("inventory_code"),
            "inventory_codes": [item.get("inventory_code")],
            "grading_company": grading_company or None,
            "grade": grade or None,
            "is_graded": is_graded,
            "is_sealed": is_sealed,
            "copy_count": 1,
            "required_sides": required_sides,
            "missing_sides": missing,
            "ready_sides": sorted(ready),
            "capture_context_hint": capture_hint,
            "capture_context_options": capture_options,
            "physical_photos_required": True,
            "policy_reasons": policy["reasons"],
            "action_required_reason": (
                f"Physical photos required: {', '.join(policy['reasons'])}"
            ),
        })

    queue.sort(
        key=lambda item: (
            str(item.get("game") or ""),
            str(item.get("set_name") or ""),
            str(item.get("name") or ""),
            str(item.get("card_number") or ""),
            str(item.get("inventory_code") or ""),
        )
    )
    return {
        "items": queue,
        "queue_count": len(queue),
        "missing_side_count": sum(len(item["missing_sides"]) for item in queue),
        "physical_items_pending": len(queue),
        "raw_items_pending": raw_pending,
        "graded_items_pending": graded_pending,
        "sealed_items_pending": sealed_pending,
        "comic_items_pending": comic_pending,
        "policy": {
            "existing_image_first": True,
            "physical_photo_threshold_minor": physical_photo_threshold_minor,
            "low_risk_raw_cards_use_canonical_storefront_media": True,
            "sealed_products_use_exact_first_party_front_photo": True,
            "comic_books_use_exact_first_party_photo": True,
        },
    }


def _launch_completeness(
    item: Any,
    *,
    collection_titles: set[str],
    publication_configured: bool,
    location_configured: bool,
    media_assets: list[Mapping[str, Any]],
    shipping_profiles: Mapping[str, Mapping[str, Any]],
    physical_photo_threshold_minor: int = DEFAULT_PHYSICAL_PHOTO_THRESHOLD_MINOR,
) -> tuple[dict[str, Any], dict[str, Any]]:
    plan = build_shopify_product_plan(
        item,
        physical_photo_threshold_minor=physical_photo_threshold_minor,
    )
    media = resolve_media(
        item,
        media_assets,
        channel="SHOPIFY",
        purpose="LISTING",
        threshold_minor=physical_photo_threshold_minor,
    )
    profile = shipping_profiles.get(str(plan["shippingProfileKey"]))
    completeness = product_completeness(
        plan,
        store_price_minor=item["store_price_minor"],
        inventory_code=item["inventory_code"],
        approved_media_count=media["approvedMediaCount"],
        existing_collection_titles=collection_titles,
        publication_configured=publication_configured,
        location_configured=location_configured,
        shipping_profile=profile,
        media_blockers=media["blockers"],
    )
    completeness["mediaReadiness"] = media
    return plan, completeness


async def _shipping_profiles(
    connection: asyncpg.Connection,
    owner_id: UUID,
) -> dict[str, dict[str, Any]]:
    rows = await connection.fetch(
        """
        select *
        from tcg.shopify_shipping_profiles
        where owner_id=$1 and active
        order by profile_key
        """,
        owner_id,
    )
    return {
        str(row["profile_key"]): dict(row)
        for row in rows
    }


async def _founder(connection: asyncpg.Connection) -> asyncpg.Record:
    owner = await _owner(connection)
    # Access role and business owner type are deliberately separate. Founder HQ
    # routes are already protected by require_platform_admin_request in main.py;
    # this helper only ensures that Shopify operations are being run for founder
    # inventory rather than a consignor owner.
    if owner["owner_type"] != "FOUNDER":
        raise HTTPException(
            status_code=403,
            detail="Shopify Founder HQ operations require founder-owned inventory",
        )
    return owner


def _supported_shipping_profile_key(value: str) -> bool:
    key = str(value or "").strip().upper()
    if key in PACKAGING_STANDARDS:
        return True
    if not key.startswith("SEALED_"):
        return False
    catalogue_key = key.removeprefix("SEALED_")
    return (
        len(catalogue_key) == 32
        and all(char in "0123456789ABCDEF" for char in catalogue_key)
    )


def _validated_shipping_package_gid(value: str | None) -> str | None:
    clean = str(value or "").strip()
    if not clean:
        return None
    prefix = "gid://shopify/Package/"
    if not clean.startswith(prefix) or not clean[len(prefix):].isdigit():
        raise HTTPException(
            status_code=422,
            detail="shipping_package_gid must be a Shopify Package GID",
        )
    return clean


@router.get("/shipping-profiles")
async def list_shipping_profiles(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    include_inactive: bool = False,
) -> dict:
    async with user_connection(
        request.app.state.db_pool, user.user_id, request.state.request_id
    ) as connection:
        owner = await _founder(connection)
        rows = await connection.fetch(
            """
            select *
            from tcg.shopify_shipping_profiles
            where owner_id=$1 and ($2::boolean or active)
            order by active desc,profile_key
            """,
            owner["id"], include_inactive,
        )
        components = await connection.fetch(
            """
            select *
            from tcg.fulfilment_cost_components
            where owner_id=$1 and ($2::boolean or active)
            order by shipping_profile_key,component_key
            """,
            owner["id"], include_inactive,
        )
        components_by_profile: dict[str, list[dict[str, Any]]] = {}
        for component in components:
            components_by_profile.setdefault(
                str(component["shipping_profile_key"]),
                [],
            ).append(dict(component))
        items = []
        for row in rows:
            item = dict(row)
            item["cost_components"] = components_by_profile.get(
                str(row["profile_key"]),
                [],
            )
            items.append(item)
        present = {str(row["profile_key"]) for row in rows if row["active"]}
        required = {"RAW_CARD", "GRADED_CARD"}
        return jsonable_encoder({
            "items": items,
            "required_profile_keys": sorted(required),
            "missing_required_profile_keys": sorted(required - present),
        })


@router.post("/shipping-profiles", status_code=201)
async def create_shipping_profile(
    payload: ShippingProfileCreate,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    if not _supported_shipping_profile_key(payload.profile_key):
        raise HTTPException(
            status_code=422,
            detail=(
                "Supported shipping profile keys are RAW_CARD, GRADED_CARD, COMIC_BOOK, "
                "GRADED_COMIC, MANGA_BOOK, FUNKO_POP_BOX or "
                "SEALED_<32-character canonical catalogue id>"
            ),
        )
    package_gid = _validated_shipping_package_gid(payload.shipping_package_gid)
    async with user_connection(
        request.app.state.db_pool, user.user_id, request.state.request_id
    ) as connection:
        owner = await _founder(connection)
        try:
            row = await connection.fetchrow(
                """
                insert into tcg.shopify_shipping_profiles(
                  owner_id,profile_key,label,weight_value,weight_unit,
                  shipping_package_gid,package_length_mm,package_width_mm,
                  package_height_mm,empty_package_weight_grams,carrier,
                  service_name,notes,created_by_user_id
                ) values($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14)
                returning *
                """,
                owner["id"], payload.profile_key, payload.label.strip(),
                payload.weight_value, payload.weight_unit, package_gid,
                payload.package_length_mm, payload.package_width_mm,
                payload.package_height_mm, payload.empty_package_weight_grams,
                str(payload.carrier or "").strip() or None,
                str(payload.service_name or "").strip() or None,
                payload.notes.strip(), user.user_id,
            )
        except asyncpg.UniqueViolationError as exc:
            raise HTTPException(
                status_code=409,
                detail="A shipping profile with this key already exists",
            ) from exc
        except asyncpg.CheckViolationError as exc:
            raise HTTPException(
                status_code=422,
                detail="Shipping profile failed database validation",
            ) from exc
        return jsonable_encoder({"profile": dict(row)})


@router.patch("/shipping-profiles/{profile_id}")
async def update_shipping_profile(
    profile_id: UUID,
    payload: ShippingProfilePatch,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    values = payload.model_dump(exclude_unset=True)
    expected_version = int(values.pop("version"))
    if "label" in values and values["label"] is not None:
        values["label"] = str(values["label"]).strip()
    if "notes" in values and values["notes"] is not None:
        values["notes"] = str(values["notes"]).strip()
    for field in ("carrier", "service_name"):
        if field in values and values[field] is not None:
            values[field] = str(values[field]).strip() or None
    if "shipping_package_gid" in values:
        values["shipping_package_gid"] = _validated_shipping_package_gid(
            values["shipping_package_gid"]
        )

    async with user_connection(
        request.app.state.db_pool, user.user_id, request.state.request_id
    ) as connection:
        owner = await _founder(connection)
        current = await connection.fetchrow(
            """
            select *
            from tcg.shopify_shipping_profiles
            where id=$1 and owner_id=$2
            for update
            """,
            profile_id, owner["id"],
        )
        if current is None:
            raise HTTPException(status_code=404, detail="Shipping profile not found")
        if int(current["version"]) != expected_version:
            raise HTTPException(
                status_code=409,
                detail={
                    "message": "Shipping profile changed",
                    "current_version": current["version"],
                },
            )
        if not values:
            return jsonable_encoder({"profile": dict(current)})

        assignments: list[str] = []
        params: list[object] = [profile_id, owner["id"], expected_version]
        for column, value in values.items():
            params.append(value)
            assignments.append(f"{column} = ${len(params)}")
        assignments.extend([
            "version = version + 1",
            "updated_at = clock_timestamp()",
        ])
        try:
            updated = await connection.fetchrow(
                f"""
                update tcg.shopify_shipping_profiles
                set {", ".join(assignments)}
                where id=$1 and owner_id=$2 and version=$3
                returning *
                """,
                *params,
            )
        except asyncpg.CheckViolationError as exc:
            raise HTTPException(
                status_code=422,
                detail="Shipping profile failed database validation",
            ) from exc
        if updated is None:
            raise HTTPException(status_code=409, detail="Shipping profile changed")
        return jsonable_encoder({"profile": dict(updated)})


@router.put(
    "/shipping-profiles/{profile_id}/cost-components/{component_key}"
)
async def upsert_fulfilment_cost_component(
    profile_id: UUID,
    component_key: str,
    payload: FulfilmentCostComponentUpsert,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    if component_key not in {"PACKAGING", "TOPLOADER"}:
        raise HTTPException(
            status_code=422,
            detail="Supported fulfilment components are PACKAGING and TOPLOADER",
        )
    unit_cost_minor = int(
        (payload.unit_cost_gbp * 100).quantize(
            Decimal("1"),
            rounding=ROUND_HALF_UP,
        )
    )
    allocation_basis = (
        "PER_ORDER" if component_key == "PACKAGING" else "PER_ITEM"
    )
    async with user_connection(
        request.app.state.db_pool, user.user_id, request.state.request_id
    ) as connection:
        owner = await _founder(connection)
        shipping_profiles = await _shipping_profiles(connection, owner["id"])
        async with connection.transaction():
            profile = await connection.fetchrow(
                """
                select id,profile_key
                from tcg.shopify_shipping_profiles
                where id=$1 and owner_id=$2
                for update
                """,
                profile_id, owner["id"],
            )
            if profile is None:
                raise HTTPException(
                    status_code=404,
                    detail="Shipping profile not found",
                )
            current = await connection.fetchrow(
                """
                select *
                from tcg.fulfilment_cost_components
                where owner_id=$1
                  and shipping_profile_key=$2
                  and component_key=$3
                for update
                """,
                owner["id"], profile["profile_key"], component_key,
            )
            try:
                if current is None:
                    if payload.version is not None:
                        raise HTTPException(
                            status_code=409,
                            detail="Fulfilment cost component no longer exists",
                        )
                    updated = await connection.fetchrow(
                        """
                        insert into tcg.fulfilment_cost_components(
                          owner_id,shipping_profile_key,component_key,label,
                          quantity,native_unit_cost_minor,native_currency,
                          accounting_unit_cost_minor_gbp,allocation_basis,
                          active,notes,created_by_user_id
                        ) values($1,$2,$3,$4,$5,$6,'GBP',$6,$7,true,$8,$9)
                        returning *
                        """,
                        owner["id"], profile["profile_key"], component_key,
                        payload.label.strip(), payload.quantity,
                        unit_cost_minor, allocation_basis,
                        payload.notes.strip(), user.user_id,
                    )
                else:
                    if (
                        payload.version is None
                        or int(current["version"]) != payload.version
                    ):
                        raise HTTPException(
                            status_code=409,
                            detail={
                                "message": "Fulfilment cost component changed",
                                "current_version": current["version"],
                            },
                        )
                    updated = await connection.fetchrow(
                        """
                        update tcg.fulfilment_cost_components
                        set label=$4,
                            quantity=$5,
                            native_unit_cost_minor=$6,
                            native_currency='GBP',
                            accounting_unit_cost_minor_gbp=$6,
                            allocation_basis=$7,
                            active=true,
                            notes=$8,
                            version=version+1,
                            updated_at=clock_timestamp()
                        where owner_id=$1
                          and shipping_profile_key=$2
                          and component_key=$3
                          and version=$9
                        returning *
                        """,
                        owner["id"], profile["profile_key"], component_key,
                        payload.label.strip(), payload.quantity,
                        unit_cost_minor, allocation_basis,
                        payload.notes.strip(), payload.version,
                    )
                    if updated is None:
                        raise HTTPException(
                            status_code=409,
                            detail="Fulfilment cost component changed",
                        )
            except asyncpg.CheckViolationError as exc:
                raise HTTPException(
                    status_code=422,
                    detail="Fulfilment cost component failed database validation",
                ) from exc
        return jsonable_encoder({"component": dict(updated)})


@router.get("/media-assets/upload-capability")
async def media_upload_capability(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    async with user_connection(
        request.app.state.db_pool, user.user_id, request.state.request_id
    ) as connection:
        await _founder(connection)
    scopes = await _client().access_scopes()
    return {
        "ready": "write_files" in scopes,
        "required_scope": "write_files",
        "granted_scopes": sorted(scopes),
        "accepted_mime_types": ["image/jpeg", "image/png", "image/webp"],
        "max_file_size_bytes": 20 * 1024 * 1024,
    }


@router.post("/media-assets/upload-target")
async def create_media_upload_target(
    payload: MediaUploadTargetRequest,
    request: Request,
    response: Response,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    filename = payload.filename.strip()
    if not filename or "/" in filename or "\\" in filename or "\x00" in filename:
        raise HTTPException(
            status_code=422,
            detail="Media filename must be a plain file name without path segments",
        )
    async with user_connection(
        request.app.state.db_pool, user.user_id, request.state.request_id
    ) as connection:
        await _founder(connection)

    client = _client()
    scopes = await client.access_scopes()
    if "write_files" not in scopes:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "Shopify media upload is not authorised for this app",
                "required_scope": "write_files",
                "manual_action": (
                    "Grant the Shopify app write_files scope, then verify the "
                    "connection again before uploading card images."
                ),
            },
        )
    target = await client.create_staged_image_upload(
        filename=filename,
        mime_type=payload.mime_type,
        file_size=payload.file_size,
    )
    response.headers["Cache-Control"] = "no-store"
    return {
        "target": target,
        "filename": filename,
        "mime_type": payload.mime_type,
        "file_size": payload.file_size,
    }


@router.get("/media-assets/intake-queue")
async def media_intake_queue(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    """Return only physical capture work required by deterministic policy."""

    settings = get_settings()
    async with user_connection(
        request.app.state.db_pool, user.user_id, request.state.request_id
    ) as connection:
        owner = await _founder(connection)
        items = await connection.fetch(
            """
            select
                i.id,i.catalogue_id,i.inventory_code,i.status,i.language,
                i.grading_company,i.grade,i.identity_confirmed,i.condition,
                i.condition_review_status,i.store_price_minor,i.market_value_minor,
                i.recommended_retail_minor,
                p.product_type,p.game,p.name,p.set_name,p.card_number,
                p.variant,p.language as catalogue_language
            from tcg.inventory_items i
            join tcg.catalogue_products p on p.id=i.catalogue_id
            where i.owner_id=$1
              and i.status in ('DRAFT','INSPECTION','APPROVED')
              and i.sale_intent='FOR_SALE'
              and p.product_type in ('CARD','SEALED','COLLECTION','COMIC')
            order by p.game,p.set_name,p.name,p.card_number,i.inventory_code
            """,
            owner["id"],
        )
        assets = await connection.fetch(
            """
            select
                catalogue_id,inventory_id,scope,side,rights_tier,source_status,
                approval_status,rights_status,shopify_file_status,capture_context
            from tcg.media_assets
            where owner_id=$1
            order by created_at,id
            """,
            owner["id"],
        )
    return jsonable_encoder(
        _build_media_intake_queue(
            [dict(row) for row in items],
            [dict(row) for row in assets],
            physical_photo_threshold_minor=settings.media_physical_photo_threshold_minor,
        )
    )


@router.get("/media-assets")
async def list_media_assets(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    async with user_connection(
        request.app.state.db_pool, user.user_id, request.state.request_id
    ) as connection:
        owner = await _founder(connection)
        rows = await connection.fetch(
            """
            select *
            from tcg.media_assets
            where owner_id=$1 or scope in ('CANONICAL_CARD','CANONICAL_PRODUCT')
            order by updated_at desc,id
            limit 250
            """,
            owner["id"],
        )
        return jsonable_encoder({"items": [dict(row) for row in rows]})


@router.post("/media-assets", status_code=201)
async def create_media_asset(
    payload: MediaAssetCreate,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    if (payload.catalogue_id is None) == (payload.inventory_id is None):
        raise HTTPException(
            status_code=422,
            detail="Provide exactly one of catalogue_id or inventory_id",
        )

    public_url = (payload.public_source_url or "").strip() or None
    evidence_url = (payload.permission_evidence_url or "").strip() or None
    for label, value in (
        ("public_source_url", public_url),
        ("permission_evidence_url", evidence_url),
    ):
        if value and not value.startswith("https://"):
            raise HTTPException(
                status_code=422,
                detail=f"Media {label} must use HTTPS",
            )

    provider = (payload.source_provider or "").strip() or None
    provider_asset_id = (payload.provider_asset_id or "").strip() or None
    if payload.source_type in {"LICENSED_PROVIDER", "OFFICIAL_PROVIDER"} and not provider:
        raise HTTPException(
            status_code=422,
            detail="Licensed/official media requires source_provider",
        )

    async with user_connection(
        request.app.state.db_pool, user.user_id, request.state.request_id
    ) as connection:
        owner = await _founder(connection)
        if payload.inventory_id is not None:
            if payload.rights_tier != FIRST_PARTY_CAPTURE:
                raise HTTPException(
                    status_code=422,
                    detail="Physical inventory media must use FIRST_PARTY_CAPTURE rights tier",
                )
            if payload.source_type not in {"FOUNDER_UPLOAD", "CONSIGNOR_UPLOAD"}:
                raise HTTPException(
                    status_code=422,
                    detail="Physical inventory media must be an owner/consignor capture",
                )
            inventory = await connection.fetchrow(
                """
                select
                    i.grading_company,i.grade,i.language,
                    p.product_type,p.language as catalogue_language,p.variant
                from tcg.inventory_items i
                join tcg.catalogue_products p on p.id=i.catalogue_id
                where i.id=$1 and i.owner_id=$2
                """,
                payload.inventory_id, owner["id"],
            )
            if inventory is None:
                raise HTTPException(status_code=404, detail="Inventory item not found")
            capture_context = str(payload.capture_context or "").strip()
            if not capture_context:
                raise HTTPException(
                    status_code=422,
                    detail="Physical inventory media requires a capture context",
                )
            product_type = str(inventory["product_type"] or "").strip().upper()
            is_sealed = product_type in {"SEALED", "COLLECTION"}
            is_graded = bool(
                str(inventory["grading_company"] or "").strip()
                and str(inventory["grade"] or "").strip()
            )
            if is_sealed and capture_context != "SEALED_PRODUCT":
                raise HTTPException(
                    status_code=422,
                    detail="Sealed products must be photographed as SEALED_PRODUCT",
                )
            if not is_sealed and capture_context == "SEALED_PRODUCT":
                raise HTTPException(
                    status_code=422,
                    detail="SEALED_PRODUCT capture context is only for sealed/collection inventory",
                )
            if is_graded and capture_context != "GRADED_SLAB":
                raise HTTPException(
                    status_code=422,
                    detail="Graded cards must be photographed as GRADED_SLAB",
                )
            if not is_sealed and not is_graded and capture_context == "GRADED_SLAB":
                raise HTTPException(
                    status_code=422,
                    detail="Raw cards cannot use the graded slab capture context",
                )
            media_language = clean_language(
                payload.media_language
                or inventory["language"]
                or inventory["catalogue_language"]
            )
            media_variant = " ".join(
                str(payload.media_variant if payload.media_variant is not None else inventory["variant"] or "")
                .strip()
                .split()
            )
            duplicate = await connection.fetchval(
                """
                select exists(
                  select 1
                  from tcg.media_assets
                  where owner_id=$1
                    and scope='INVENTORY_ITEM'
                    and inventory_id=$2
                    and side=$3
                    and approval_status <> 'REJECTED'
                    and shopify_file_status <> 'FAILED'
                    and source_status <> 'REVOKED'
                )
                """,
                owner["id"], payload.inventory_id, payload.side,
            )
            if duplicate:
                raise HTTPException(
                    status_code=409,
                    detail="An active media asset already exists for this physical item side",
                )
            scope = "INVENTORY_ITEM"
            provider = provider or "Drop Rate"
        else:
            if payload.rights_tier == FIRST_PARTY_CAPTURE:
                raise HTTPException(
                    status_code=422,
                    detail="FIRST_PARTY_CAPTURE must be tied to an exact Inventory ID",
                )
            catalogue = await connection.fetchrow(
                """
                select product_type,language,variant
                from tcg.catalogue_products
                where id=$1
                """,
                payload.catalogue_id,
            )
            if catalogue is None:
                raise HTTPException(status_code=404, detail="Catalogue product not found")
            if payload.capture_context is not None:
                raise HTTPException(
                    status_code=422,
                    detail="Canonical media cannot declare a physical capture context",
                )
            capture_context = None
            media_language = clean_language(
                payload.media_language or catalogue["language"]
            )
            if not media_language:
                raise HTTPException(
                    status_code=422,
                    detail="Canonical media requires an explicit language/region",
                )
            catalogue_language = clean_language(catalogue["language"])
            if catalogue_language and media_language != catalogue_language:
                raise HTTPException(
                    status_code=422,
                    detail="Canonical media language does not match the catalogue product",
                )
            media_variant = " ".join(
                str(payload.media_variant if payload.media_variant is not None else catalogue["variant"] or "")
                .strip()
                .split()
            )
            catalogue_variant = " ".join(str(catalogue["variant"] or "").strip().split())
            if media_variant.casefold() != catalogue_variant.casefold():
                raise HTTPException(
                    status_code=422,
                    detail="Canonical media variant/art does not match the catalogue product",
                )
            product_type = str(catalogue["product_type"] or "").strip().upper()
            scope = "CANONICAL_CARD" if product_type == "CARD" else "CANONICAL_PRODUCT"
            duplicate = await connection.fetchval(
                """
                select exists(
                  select 1
                  from tcg.media_assets
                  where owner_id=$1
                    and scope=$2
                    and catalogue_id=$3
                    and lower(coalesce(media_language,''))=lower($4)
                    and lower(coalesce(media_variant,''))=lower($5)
                    and side=$6
                    and approval_status <> 'REJECTED'
                    and shopify_file_status <> 'FAILED'
                    and source_status <> 'REVOKED'
                )
                """,
                owner["id"], scope, payload.catalogue_id, media_language,
                media_variant, payload.side,
            )
            if duplicate:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "An active media asset already exists for this exact canonical card side"
                        if scope == "CANONICAL_CARD"
                        else "An active media asset already exists for this exact canonical product side"
                    ),
                )

        row = await connection.fetchrow(
            """
            insert into tcg.media_assets(
              owner_id,catalogue_id,inventory_id,scope,side,source_type,rights_tier,
              source_provider,provider_asset_id,source_reference,public_source_url,
              permission_evidence_url,media_language,media_variant,capture_context,
              rights_basis,alt_text,created_by_user_id
            ) values(
              $1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18
            )
            returning *
            """,
            owner["id"], payload.catalogue_id, payload.inventory_id, scope,
            payload.side, payload.source_type, payload.rights_tier,
            provider, provider_asset_id, payload.source_reference.strip(),
            public_url, evidence_url, media_language, media_variant,
            capture_context, (payload.rights_basis or "").strip() or None,
            payload.alt_text.strip(), user.user_id,
        )
        return jsonable_encoder({"asset": dict(row)})


@router.post("/media-assets/{asset_id}/approve")
async def approve_media_asset(
    asset_id: UUID,
    payload: MediaAssetApprove,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    async with user_connection(
        request.app.state.db_pool, user.user_id, request.state.request_id
    ) as connection:
        owner = await _founder(connection)
        asset = await connection.fetchrow(
            """
            select m.*,p.language as catalogue_language,p.variant as catalogue_variant
            from tcg.media_assets m
            left join tcg.catalogue_products p on p.id=m.catalogue_id
            where m.id=$1 and m.owner_id=$2
            """,
            asset_id, owner["id"],
        )
        if asset is None:
            raise HTTPException(status_code=404, detail="Media asset not found")
        if asset["version"] != payload.version:
            raise HTTPException(
                status_code=409,
                detail={
                    "message": "Media asset changed",
                    "current_version": asset["version"],
                },
            )
        if str(asset["source_status"] or "") != "ACTIVE":
            raise HTTPException(
                status_code=422,
                detail="Inactive, dead or revoked media cannot be approved",
            )

        tier = str(asset["rights_tier"] or "")
        if tier == FIRST_PARTY_CAPTURE and asset["scope"] != "INVENTORY_ITEM":
            raise HTTPException(
                status_code=422,
                detail="First-party capture must belong to an exact inventory item",
            )
        if tier == STOREFRONT_ALLOWED and asset["scope"] == "CANONICAL_CARD":
            media_language = clean_language(asset["media_language"])
            catalogue_language = clean_language(asset["catalogue_language"])
            if not media_language:
                raise HTTPException(
                    status_code=422,
                    detail="Storefront canonical media requires explicit language evidence",
                )
            if catalogue_language and media_language != catalogue_language:
                raise HTTPException(
                    status_code=422,
                    detail="Storefront canonical media language does not match catalogue identity",
                )
            media_variant = " ".join(str(asset["media_variant"] or "").strip().split())
            catalogue_variant = " ".join(str(asset["catalogue_variant"] or "").strip().split())
            if media_variant.casefold() != catalogue_variant.casefold():
                raise HTTPException(
                    status_code=422,
                    detail="Storefront canonical media variant/art does not match catalogue identity",
                )
            if not (
                payload.rights_basis.strip()
                or str(asset["permission_evidence_url"] or "").strip()
            ):
                raise HTTPException(
                    status_code=422,
                    detail="Storefront canonical media requires permission evidence",
                )

        row = await connection.fetchrow(
            """
            update tcg.media_assets
            set rights_status='VERIFIED',
                rights_basis=$4,
                approval_status='APPROVED',
                alt_text=$5,
                approved_by_user_id=$6,
                approved_at=clock_timestamp(),
                rights_verified_at=clock_timestamp(),
                source_checked_at=clock_timestamp(),
                source_status_note='Source and rights reviewed during approval',
                updated_at=clock_timestamp(),
                version=version+1
            where id=$1 and owner_id=$2 and version=$3
            returning *
            """,
            asset_id, owner["id"], payload.version,
            payload.rights_basis.strip(), payload.alt_text.strip(),
            user.user_id,
        )
        if row is None:
            raise HTTPException(status_code=409, detail="Media asset changed during approval")
        return jsonable_encoder({"asset": dict(row)})


@router.post("/media-assets/{asset_id}/revoke")
async def revoke_media_asset(
    asset_id: UUID,
    payload: MediaAssetRevoke,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    async with user_connection(
        request.app.state.db_pool, user.user_id, request.state.request_id
    ) as connection:
        owner = await _founder(connection)
        row = await connection.fetchrow(
            """
            update tcg.media_assets
            set source_status='REVOKED',
                rights_status='REJECTED',
                approval_status='REJECTED',
                revoked_at=clock_timestamp(),
                revoked_by_user_id=$4,
                revocation_reason=$5,
                updated_at=clock_timestamp(),
                version=version+1
            where id=$1 and owner_id=$2 and version=$3
            returning *
            """,
            asset_id, owner["id"], payload.version,
            user.user_id, payload.reason.strip(),
        )
        if row is None:
            current = await connection.fetchrow(
                "select version from tcg.media_assets where id=$1 and owner_id=$2",
                asset_id, owner["id"],
            )
            if current is None:
                raise HTTPException(status_code=404, detail="Media asset not found")
            raise HTTPException(
                status_code=409,
                detail={
                    "message": "Media asset changed",
                    "current_version": current["version"],
                },
            )
        return jsonable_encoder({"asset": dict(row), "revoked": True})


@router.post("/media-assets/{asset_id}/source-status")
async def set_media_source_status(
    asset_id: UUID,
    payload: MediaAssetSourceStatus,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    async with user_connection(
        request.app.state.db_pool, user.user_id, request.state.request_id
    ) as connection:
        owner = await _founder(connection)
        row = await connection.fetchrow(
            """
            update tcg.media_assets
            set source_status=$4,
                source_status_note=$5,
                source_checked_at=clock_timestamp(),
                updated_at=clock_timestamp(),
                version=version+1
            where id=$1
              and owner_id=$2
              and version=$3
              and source_status <> 'REVOKED'
            returning *
            """,
            asset_id,
            owner["id"],
            payload.version,
            payload.status,
            payload.note.strip(),
        )
        if row is None:
            current = await connection.fetchrow(
                """
                select version,source_status
                from tcg.media_assets
                where id=$1 and owner_id=$2
                """,
                asset_id,
                owner["id"],
            )
            if current is None:
                raise HTTPException(status_code=404, detail="Media asset not found")
            if current["source_status"] == "REVOKED":
                raise HTTPException(
                    status_code=409,
                    detail="Revoked media cannot be reactivated",
                )
            raise HTTPException(
                status_code=409,
                detail={
                    "message": "Media asset changed",
                    "current_version": current["version"],
                },
            )
        return jsonable_encoder({"asset": dict(row)})


@router.post("/media-assets/{asset_id}/sync")
async def sync_media_asset(
    asset_id: UUID,
    payload: MediaAssetSync,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    client = _client()
    async with user_connection(
        request.app.state.db_pool, user.user_id, request.state.request_id
    ) as connection:
        owner = await _founder(connection)
        shipping_profiles = await _shipping_profiles(connection, owner["id"])
        async with connection.transaction():
            asset = await connection.fetchrow(
                """
                select *
                from tcg.media_assets
                where id=$1 and owner_id=$2
                for update
                """,
                asset_id, owner["id"],
            )
            if asset is None:
                raise HTTPException(status_code=404, detail="Media asset not found")
            if asset["version"] != payload.version:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "message": "Media asset changed",
                        "current_version": asset["version"],
                    },
                )
            if asset["approval_status"] != "APPROVED" or asset["rights_status"] != "VERIFIED":
                raise HTTPException(
                    status_code=422,
                    detail="Media must be rights-verified and approved before Shopify sync",
                )
            if str(asset["source_status"] or "") != "ACTIVE" or asset["revoked_at"] is not None:
                raise HTTPException(
                    status_code=422,
                    detail="Inactive, dead or revoked media cannot be sent to Shopify",
                )
            if str(asset["rights_tier"] or "") not in {
                STOREFRONT_ALLOWED,
                FIRST_PARTY_CAPTURE,
            }:
                raise HTTPException(
                    status_code=422,
                    detail="This media rights tier may never be sent to Shopify",
                )
            if (
                str(asset["rights_tier"] or "") == STOREFRONT_ALLOWED
                and asset["scope"] != "CANONICAL_CARD"
            ):
                raise HTTPException(
                    status_code=422,
                    detail="STOREFRONT_ALLOWED reusable media must be canonical-card media",
                )
            if (
                str(asset["rights_tier"] or "") == FIRST_PARTY_CAPTURE
                and asset["scope"] != "INVENTORY_ITEM"
            ):
                raise HTTPException(
                    status_code=422,
                    detail="FIRST_PARTY_CAPTURE media must belong to an exact inventory item",
                )
            source_url = str(asset["public_source_url"] or "").strip()
            if not source_url:
                raise HTTPException(
                    status_code=422,
                    detail="Approved media has no public HTTPS source URL",
                )
            current_status = str(asset["shopify_file_status"])
            if current_status == "FAILED":
                raise HTTPException(
                    status_code=409,
                    detail="Shopify file processing previously failed; review the asset source",
                )

            file_row: dict[str, Any] | None = None
            if current_status == "NOT_UPLOADED":
                file_row = await client.create_file_from_url(
                    source_url=source_url,
                    alt_text=str(asset["alt_text"]),
                )
            elif current_status in {"UPLOADED", "PROCESSING"}:
                file_id = str(asset["shopify_file_gid"] or "")
                if not file_id:
                    raise HTTPException(
                        status_code=409,
                        detail="Media registry is missing the Shopify file ID",
                    )
                try:
                    file_row = await client.get_file(file_id)
                except ShopifyFileNotFound:
                    # Shopify no longer has the file (deleted, or dropped while
                    # processing): make it again from the same approved source.
                    logger.warning("SHOPIFY_MEDIA_FILE_MISSING asset_id=%s file=%s; creating it again",
                                   asset_id, file_id)
                    file_row = await client.create_file_from_url(
                        source_url=source_url,
                        alt_text=str(asset["alt_text"]),
                    )
            elif current_status == "READY":
                if str(asset.get("shopify_cdn_url") or "").strip():
                    return jsonable_encoder({"asset": dict(asset), "ready": True})
                file_id = str(asset["shopify_file_gid"] or "")
                if not file_id:
                    raise HTTPException(
                        status_code=409,
                        detail="Ready media is missing its Shopify file ID",
                    )
                file_row = await client.get_file(file_id)

            if not isinstance(file_row, dict):
                raise HTTPException(status_code=502, detail="Shopify file response is invalid")
            file_id = str(file_row.get("id") or "").strip()
            file_status = str(file_row.get("fileStatus") or "").strip().upper()
            image = file_row.get("image")
            cdn_url = (
                str(image.get("url") or "").strip()
                if isinstance(image, dict)
                else ""
            )
            if not file_id or file_status not in {"UPLOADED","PROCESSING","READY","FAILED"}:
                raise HTTPException(
                    status_code=502,
                    detail="Shopify returned an unsupported file state",
                )
            row = await connection.fetchrow(
                """
                update tcg.media_assets
                set shopify_file_gid=$3,
                    shopify_file_status=$4,
                    shopify_error=case when $4='FAILED'
                      then 'Shopify file processing failed' else null end,
                    shopify_cdn_url=case
                      when nullif($5,'') is not null then $5
                      else shopify_cdn_url
                    end,
                    updated_at=clock_timestamp(),
                    version=version+1
                where id=$1 and owner_id=$2
                returning *
                """,
                asset_id, owner["id"], file_id, file_status, cdn_url,
            )
            if file_status == "READY" and not str(row["shopify_cdn_url"] or "").strip():
                raise HTTPException(
                    status_code=502,
                    detail="Shopify ready image is missing its delivery URL",
                )
            return jsonable_encoder({
                "asset": dict(row),
                "ready": file_status == "READY",
            })


@router.get("/product-preview/{inventory_id}")
async def shopify_product_preview(
    inventory_id: UUID,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    settings = get_settings()
    client = _client()
    async with user_connection(
        request.app.state.db_pool, user.user_id, request.state.request_id
    ) as connection:
        owner = await _founder(connection)
        shipping_profiles = await _shipping_profiles(connection, owner["id"])
        item = await connection.fetchrow(
            """
            select
                i.*, p.product_type, p.game, p.name, p.set_name, p.card_number,
                p.variant, p.rarity, p.language as catalogue_language,
                """ + LIBRARY_COLUMN + """,
                sl.id as registered_location_id,
                sl.active as registered_location_active
            from tcg.inventory_items i
            join tcg.catalogue_products p on p.id=i.catalogue_id
            left join tcg.storage_locations sl on sl.id=i.storage_location_id
            where i.id=$1 and i.owner_id=$2
            """,
            inventory_id, owner["id"],
        )
        if item is None:
            raise HTTPException(status_code=404, detail="Inventory item not found")
        # English display words for a Japanese printing's listing text (19 Dec 2026; switch off).
        item = (await english_display.attach_listing_text(connection, [dict(item)]))[0]
        media_rows = await connection.fetch(
            """
            select *
            from tcg.media_assets
            where (
                (scope='INVENTORY_ITEM' and inventory_id=$1)
                or
                (scope='CANONICAL_CARD' and catalogue_id=$2)
              )
            order by scope,side,created_at,id
            """,
            item["id"], item["catalogue_id"],
        )
        media_assets = [dict(row) for row in media_rows]
        try:
            collection_titles = await client.list_collection_titles()
        except ShopifyApiError as exc:
            raise HTTPException(
                status_code=502,
                detail={
                    "message": "Could not verify Shopify collections",
                    "retryable": exc.retryable,
                },
            ) from exc

        plan, completeness = _launch_completeness(
            item,
            collection_titles=collection_titles,
            publication_configured=bool(settings.shopify_publication_gid),
            location_configured=bool(settings.shopify_location_gid),
            media_assets=media_assets,
            shipping_profiles=shipping_profiles,
            physical_photo_threshold_minor=settings.media_physical_photo_threshold_minor,
        )
        operational_missing = _test_sync_missing(
            item,
            physical_photo_threshold_minor=settings.media_physical_photo_threshold_minor,
        )
        return jsonable_encoder({
            "inventory": {
                "id": item["id"],
                "inventory_code": item["inventory_code"],
                "version": item["version"],
                "status": item["status"],
                "name": item["name"],
                "store_price_minor": item["store_price_minor"],
            },
            "operationalReady": not operational_missing,
            "operationalBlockers": operational_missing,
            "launchReady": not operational_missing and completeness["complete"],
            "productPlan": plan,
            "productCompleteness": completeness,
            "shopifyCollections": sorted(collection_titles),
        })


@router.get("/test-sync")
async def test_sync_status(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    settings = get_settings()
    client = _client()
    try:
        collection_titles = await client.list_collection_titles()
    except ShopifyApiError:
        collection_titles = set()
    async with user_connection(
        request.app.state.db_pool, user.user_id, request.state.request_id
    ) as connection:
        owner = await _founder(connection)
        shipping_profiles = await _shipping_profiles(connection, owner["id"])
        pool = await connection.fetch(
            """
            select
                i.id, i.catalogue_id, i.owner_id,
                i.inventory_code, i.version, i.status,
                i.identity_confirmed, i.acquisition_cost_minor,
                i.store_price_minor, i.market_value_minor, i.recommended_retail_minor,
                i.storage_location_id, i.language,
                i.condition, i.condition_review_status, i.seal_status, i.grading_company, i.grade,
                p.product_type, p.game, p.name, p.set_name, p.card_number,
                p.variant, p.rarity, p.language as catalogue_language,
                """ + LIBRARY_COLUMN + """,
                sl.id as registered_location_id,
                sl.active as registered_location_active
            from tcg.inventory_items i
            join tcg.catalogue_products p on p.id=i.catalogue_id
            left join tcg.storage_locations sl on sl.id=i.storage_location_id
            left join tcg.shopify_inventory_links sil on sil.inventory_id=i.id
            left join tcg.listing_inventory_members lim
              on lim.inventory_id=i.id and lim.state <> 'REMOVED'
            where i.owner_id=$1
              and i.status in ('DRAFT','INSPECTION','APPROVED')
              and i.sale_intent='FOR_SALE'
              and sil.id is null
              and lim.id is null
            order by i.updated_at, i.inventory_code
            """,
            owner["id"],
        )
        media_rows = await connection.fetch(
            """
            select *
            from tcg.media_assets
            order by scope,side,created_at,id
            """
        )
        media_assets = [dict(row) for row in media_rows]
        candidates: list[dict[str, Any]] = []
        blocked_items: list[dict[str, Any]] = []
        blocker_counts: dict[str, int] = {}
        eligible_count = 0
        launch_ready_count = 0
        launch_blocker_counts: dict[str, int] = {}
        for row in pool:
            missing = _test_sync_missing(
                row,
                physical_photo_threshold_minor=settings.media_physical_photo_threshold_minor,
            )
            _, launch = _launch_completeness(
                row,
                collection_titles=collection_titles,
                publication_configured=bool(settings.shopify_publication_gid),
                location_configured=bool(settings.shopify_location_gid),
                media_assets=_media_assets_for_item(row, media_assets),
                shipping_profiles=shipping_profiles,
                physical_photo_threshold_minor=settings.media_physical_photo_threshold_minor,
            )
            if not missing:
                eligible_count += 1
                if launch["complete"]:
                    launch_ready_count += 1
                for blocker in launch["blockers"]:
                    launch_blocker_counts[blocker] = (
                        launch_blocker_counts.get(blocker, 0) + 1
                    )
                if len(candidates) < 25:
                    candidate = dict(row)
                    candidate["launch_ready"] = launch["complete"]
                    candidate["launch_blockers"] = launch["blockers"]
                    candidates.append(candidate)
                continue
            for blocker in missing:
                blocker_counts[blocker] = blocker_counts.get(blocker, 0) + 1
            blocked_items.append({
                "id": row["id"],
                "inventory_code": row["inventory_code"],
                "name": row["name"],
                "card_number": row["card_number"],
                "variant": row["variant"],
                "status": row["status"],
                "missing": missing,
            })
        blocked_items.sort(
            key=lambda item: (len(item["missing"]), item["inventory_code"])
        )
        counts = await connection.fetchrow(
            """
            select
              count(*) filter(where test_mode and sync_state='PUBLISHED')::int as published_test,
              count(*) filter(where test_mode and sync_state='SOLD')::int as sold_test,
              count(*) filter(where test_mode and sync_state='ERROR')::int as error_test
            from tcg.shopify_inventory_links
            where owner_id=$1
            """,
            owner["id"],
        )
        return jsonable_encoder({
            "test_publish_enabled": settings.shopify_test_publish_enabled,
            "bulk_publish_enabled": settings.shopify_publish_enabled,
            "location_configured": bool(settings.shopify_location_gid),
            "publication_configured": bool(settings.shopify_publication_gid),
            "candidates": candidates,
            "readiness": {
                "considered": len(pool),
                "eligible": eligible_count,
                "blocked": len(pool) - eligible_count,
                "blockers": blocker_counts,
                "next_items": blocked_items[:10],
            },
            "launch_readiness": {
                "ready": launch_ready_count,
                "blocked": len(pool) - launch_ready_count,
                "blockers": launch_blocker_counts,
                "verified_collections": sorted(collection_titles),
                "media_registry_status": "ACTIVE_FAIL_CLOSED",
                "shipping_profile_keys": sorted(shipping_profiles),
                "missing_shipping_profile_keys": sorted(
                    {"RAW_CARD", "GRADED_CARD"} - set(shipping_profiles)
                ),
            },
            "counts": dict(counts),
        })


async def reconcile_shopify_product_prices(
    pool: Any,
    *,
    limit: int = 50,
    request_id: str = "",
    client: ShopifyAdminClient | None = None,
) -> dict[str, Any]:
    """Reconcile canonical Store Price to published single-item Shopify variants.

    This automation path is deliberately narrower than the founder price-sync UI:
    only non-test, non-pooled, unreserved PUBLISHED links are eligible. PostgreSQL
    selects candidates and revalidates exact link/inventory versions after remote
    read-back; no database transaction is held across Shopify I/O.
    """

    if limit < 1 or limit > 100:
        raise ValueError("limit must be between 1 and 100")

    shopify = client or _client()
    async with pool.acquire() as connection:
        candidates_value = await connection.fetchval(
            "select tcg.shopify_price_sync_candidates($1)",
            limit,
        )
    candidates = (
        [dict(row) for row in candidates_value]
        if isinstance(candidates_value, list)
        else []
    )

    results: list[dict[str, Any]] = []
    for candidate in candidates:
        key = str(candidate["link_id"])
        if key in _PRICE_PUSH_IN_FLIGHT:
            # A seller's price change is writing this listing right now
            # (push_listing_price_now). Leave it; if that write fails the
            # listing is still a candidate on the next pass.
            continue
        _PRICE_PUSH_IN_FLIGHT.add(key)
        try:
            results.append(
                await _push_candidate_price(pool, shopify, candidate, request_id)
            )
        finally:
            _PRICE_PUSH_IN_FLIGHT.discard(key)

    return jsonable_encoder({
        "candidate_count": len(candidates),
        "synced_count": sum(1 for item in results if item.get("status") == "SYNCED"),
        "retry_required_count": sum(
            1 for item in results if item.get("status") == "RETRY_REQUIRED"
        ),
        "failed_count": sum(
            1
            for item in results
            if item.get("status") in {"SHOPIFY_ERROR", "SHOPIFY_MISMATCH"}
        ),
        "results": results,
    })


# Listings whose price is being written to Shopify by this process right now.
# The background pass and a seller's own price change share it, so one listing
# is never written by both at once. With more than one API process the second
# write would carry the same price and tcg.finalize_shopify_price_sync records
# only one of them (the link version has moved on).
_PRICE_PUSH_IN_FLIGHT: set[str] = set()
PRICE_PUSH_TIMEOUT_SECONDS = 4.0


async def _push_candidate_price(
    pool: Any,
    shopify: ShopifyAdminClient,
    candidate: dict[str, Any],
    request_id: str,
) -> dict[str, Any]:
    """Write one candidate's Store Price to its Shopify variant and record it.

    Shared by the background pass and push_listing_price_now. Shopify is read
    back before PostgreSQL re-checks the exact link and inventory versions; no
    database transaction is held across Shopify I/O.
    """

    target_price = int(candidate["store_price_minor"])
    # The candidate may have been read a while ago (the pass works through a
    # batch). Look again immediately before writing: if the price, either
    # version or the listing's eligibility changed, a newer price is already
    # on its way (or there) and this older one must not overwrite it.
    try:
        current = await _listing_price_state(pool, candidate["inventory_id"])
    except asyncpg.UndefinedFunctionError:
        current = candidate  # migration 20261214160000 not applied yet: as before it
    else:
        if (
            current is None
            or not current.get("eligible")
            or str(current["link_id"]) != str(candidate["link_id"])
            or int(current["link_version"]) != int(candidate["link_version"])
            or int(current["inventory_version"]) != int(candidate["inventory_version"])
            or int(current["store_price_minor"]) != target_price
        ):
            return {
                "inventory_id": candidate["inventory_id"],
                "inventory_code": candidate["inventory_code"],
                "status": "SUPERSEDED",
                "retryable": False,
            }
    try:
        remote = await shopify.update_variant_price(
            product_id=str(candidate["shopify_product_gid"]),
            variant_id=str(candidate["shopify_variant_gid"]),
            price=_money(target_price),
        )
    except ShopifyApiError as exc:
        return {
            "inventory_id": candidate["inventory_id"],
            "inventory_code": candidate["inventory_code"],
            "status": "SHOPIFY_ERROR",
            "retryable": bool(exc.retryable),
        }

    if str(remote.get("id") or "") != str(candidate["shopify_variant_gid"]):
        return {
            "inventory_id": candidate["inventory_id"],
            "inventory_code": candidate["inventory_code"],
            "status": "SHOPIFY_MISMATCH",
            "detail": "Shopify returned a different variant",
            "retryable": False,
        }

    try:
        remote_price_minor = _minor(remote.get("price"), field="variant price")
    except ShopifyProcessingError:
        return {
            "inventory_id": candidate["inventory_id"],
            "inventory_code": candidate["inventory_code"],
            "status": "SHOPIFY_MISMATCH",
            "detail": "Shopify returned an invalid variant price",
            "retryable": False,
        }

    if remote_price_minor != target_price:
        return {
            "inventory_id": candidate["inventory_id"],
            "inventory_code": candidate["inventory_code"],
            "status": "SHOPIFY_MISMATCH",
            "detail": "Shopify price readback does not match Drop Rate",
            "retryable": False,
        }

    async with pool.acquire() as connection:
        finalized = await connection.fetchval(
            """
            select tcg.finalize_shopify_price_sync(
              $1,$2,$3,$4,$5,$6,$7
            )
            """,
            UUID(str(candidate["link_id"])),
            UUID(str(candidate["owner_id"])),
            int(candidate["link_version"]),
            UUID(str(candidate["inventory_id"])),
            int(candidate["inventory_version"]),
            target_price,
            request_id,
        )

    if not isinstance(finalized, dict) or finalized.get("status") != "SYNCED":
        # Shopify now holds target_price but the link could not record it
        # (something changed during the call). If that price is no longer the
        # saved one, the link must say what Shopify really holds, or a newer
        # price already recorded as sent would never be sent again.
        await _record_price_written(pool, candidate, target_price, request_id)
    if not isinstance(finalized, dict):
        return {
            "inventory_id": candidate["inventory_id"],
            "inventory_code": candidate["inventory_code"],
            "status": "RETRY_REQUIRED",
            "detail": "Price sync finalization returned no durable result",
            "retryable": True,
        }
    return finalized


async def _listing_price_state(pool: Any, inventory_id: Any) -> dict[str, Any] | None:
    """One listing as the price sync sees it now (tcg.shopify_price_sync_candidate)."""

    async with pool.acquire() as connection:
        value = await connection.fetchval(
            "select tcg.shopify_price_sync_candidate($1)", UUID(str(inventory_id))
        )
    return dict(value) if isinstance(value, dict) else None


async def _record_price_written(
    pool: Any, candidate: dict[str, Any], written_price: int, request_id: str
) -> None:
    try:
        async with pool.acquire() as connection:
            await connection.fetchval(
                "select tcg.record_shopify_price_written($1,$2,$3,$4,$5,$6)",
                UUID(str(candidate["link_id"])),
                UUID(str(candidate["owner_id"])),
                UUID(str(candidate["inventory_id"])),
                str(candidate["shopify_variant_gid"]),
                written_price,
                request_id,
            )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.error(
            "SHOPIFY_PRICE_WRITE_NOT_RECORDED inventory_id=%s reason=%s",
            candidate["inventory_id"],
            type(exc).__name__,
        )


async def push_listing_price_now(
    pool: Any,
    *,
    inventory_id: UUID,
    inventory_version: int,
    price_minor: int,
    request_id: str = "",
    client: ShopifyAdminClient | None = None,
    timeout_seconds: float = PRICE_PUSH_TIMEOUT_SECONDS,
) -> str:
    """Send one listing's just-saved price to Shopify without waiting for the pass.

    Reads this one listing with the price sync's own conditions
    (tcg.shopify_price_sync_candidate: published, single-copy, not held for a
    buyer, not a test) and writes through the background pass's own
    write/read-back/record step, so the two cannot disagree about what may be
    written.

    Returns:

    * ``UPDATED``: Shopify read back the new price and the link records it.
    * ``PENDING``: the listing is live but the price is not there yet
      (Shopify slow, throttled or failed; the pass is writing it; it is held
      for a buyer). The background pass sends it.
    * ``NOT_UPDATED``: the listing is shared with other copies; a single
      copy's price is never written to it.
    * ``NOT_LISTED``: there is no live listing.
    * ``UNKNOWN``: the listing could not be read.

    Never raises: the saved price is already committed and must stand
    whatever Shopify does.
    """

    known: str | None = None

    async def push() -> str:
        nonlocal known
        state = await _listing_price_state(pool, inventory_id)
        if state is None or state.get("sync_state") != "PUBLISHED":
            return "NOT_LISTED"
        if state.get("pooled"):
            return "NOT_UPDATED"
        known = "PENDING"
        if (
            int(state["inventory_version"]) != int(inventory_version)
            or state.get("store_price_minor") is None
            or int(state["store_price_minor"]) != int(price_minor)
        ):
            # Changed again since this request saved it; the later change
            # (or the pass) sends the current price.
            return "PENDING"
        if not state.get("eligible"):
            # Already the recorded shop price, or held for a buyer right now.
            return (
                "UPDATED"
                if state.get("synced_price_minor") == int(price_minor)
                and not state.get("reserved")
                else "PENDING"
            )
        key = str(state["link_id"])
        if key in _PRICE_PUSH_IN_FLIGHT:
            return "PENDING"
        _PRICE_PUSH_IN_FLIGHT.add(key)
        try:
            outcome = await _push_candidate_price(
                pool, client or _client(), state, request_id
            )
        finally:
            _PRICE_PUSH_IN_FLIGHT.discard(key)
        return "UPDATED" if outcome.get("status") == "SYNCED" else "PENDING"

    try:
        return await asyncio.wait_for(push(), timeout=timeout_seconds)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # timeout, Shopify, database: the save stands
        logger.warning(
            "SHOPIFY_PRICE_PUSH_DEFERRED inventory_id=%s reason=%s",
            inventory_id,
            type(exc).__name__,
        )
        return known or "UNKNOWN"


@router.post("/price-sync")
async def sync_shopify_prices(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    limit: int = 25,
) -> dict:
    """Synchronise changed Drop Rate Store Prices to existing Shopify variants.

    This endpoint is deliberately price-only. It never publishes products,
    changes quantity, alters shipping configuration or moves inventory state.

    Pooled Shopify offers are excluded: their shared variant price must be
    changed by an offer-level price sync, never by one physical member.
    """
    if limit < 1 or limit > 100:
        raise HTTPException(status_code=422, detail="limit must be between 1 and 100")

    client = _client()

    # Phase 1: short owner-scoped snapshot. No external I/O while DB is held.
    async with user_connection(
        request.app.state.db_pool,
        user.user_id,
        request.state.request_id,
    ) as connection:
        owner = await _founder(connection)
        owner_id = owner["id"]
        rows = await connection.fetch(
            """
            select
                sil.id as link_id,
                sil.version as link_version,
                sil.sync_state,
                sil.shopify_product_gid,
                sil.shopify_variant_gid,
                sil.synced_price_minor,
                i.id as inventory_id,
                i.version as inventory_version,
                i.inventory_code,
                i.status as inventory_status,
                i.store_price_minor
            from tcg.shopify_inventory_links sil
            join tcg.inventory_items i on i.id=sil.inventory_id
            where sil.owner_id=$1
              and sil.sync_state in ('DRAFT','PUBLISHED')
              and i.status='APPROVED'
              and i.sale_intent='FOR_SALE'
              and i.store_price_minor is not null
              and i.store_price_minor <> sil.synced_price_minor
              and sil.listing_key not like 'shopify-pool:%'
            order by sil.last_synced_at,sil.id
            limit $2
            """,
            owner_id,
            limit,
        )
        candidates = [dict(row) for row in rows]

    results: list[dict[str, Any]] = []

    # Phase 2: Shopify I/O with no DB transaction open.
    for candidate in candidates:
        target_price = int(candidate["store_price_minor"])
        try:
            remote = await client.update_variant_price(
                product_id=str(candidate["shopify_product_gid"]),
                variant_id=str(candidate["shopify_variant_gid"]),
                price=_money(target_price),
            )
        except ShopifyApiError as exc:
            results.append({
                "inventory_id": candidate["inventory_id"],
                "inventory_code": candidate["inventory_code"],
                "status": "SHOPIFY_ERROR",
                "retryable": exc.retryable,
            })
            continue

        if str(remote.get("id") or "") != str(candidate["shopify_variant_gid"]):
            results.append({
                "inventory_id": candidate["inventory_id"],
                "inventory_code": candidate["inventory_code"],
                "status": "SHOPIFY_MISMATCH",
                "detail": "Shopify returned a different variant",
            })
            continue
        try:
            remote_price_minor = _minor(remote.get("price"), field="variant price")
        except ShopifyProcessingError:
            results.append({
                "inventory_id": candidate["inventory_id"],
                "inventory_code": candidate["inventory_code"],
                "status": "SHOPIFY_MISMATCH",
                "detail": "Shopify returned an invalid variant price",
            })
            continue
        if remote_price_minor != target_price:
            results.append({
                "inventory_id": candidate["inventory_id"],
                "inventory_code": candidate["inventory_code"],
                "status": "SHOPIFY_MISMATCH",
                "detail": "Shopify price readback does not match Drop Rate",
            })
            continue

        # Phase 3: re-lock and verify the exact snapshot is still current.
        async with user_connection(
            request.app.state.db_pool,
            user.user_id,
            request.state.request_id,
        ) as connection:
            current_owner = await _founder(connection)
            if current_owner["id"] != owner_id:
                raise HTTPException(
                    status_code=409,
                    detail="Owner context changed during Shopify price sync",
                )
            async with connection.transaction():
                current = await connection.fetchrow(
                    """
                    select
                        sil.id as link_id,
                        sil.version as link_version,
                        sil.sync_state,
                        sil.synced_price_minor,
                        i.id as inventory_id,
                        i.version as inventory_version,
                        i.status as inventory_status,
                        i.sale_intent,
                        i.store_price_minor
                    from tcg.shopify_inventory_links sil
                    join tcg.inventory_items i on i.id=sil.inventory_id
                    where sil.id=$1
                      and sil.owner_id=$2
                    for update of sil,i
                    """,
                    candidate["link_id"],
                    owner_id,
                )
                if (
                    current is None
                    or int(current["link_version"]) != int(candidate["link_version"])
                    or int(current["inventory_version"]) != int(candidate["inventory_version"])
                    or current["sync_state"] not in {"DRAFT", "PUBLISHED"}
                    or current["inventory_status"] != "APPROVED"
                    or current["sale_intent"] != "FOR_SALE"
                    or current["store_price_minor"] is None
                    or int(current["store_price_minor"]) != target_price
                ):
                    results.append({
                        "inventory_id": candidate["inventory_id"],
                        "inventory_code": candidate["inventory_code"],
                        "status": "RETRY_REQUIRED",
                        "detail": "Drop Rate state changed while Shopify was updating",
                    })
                    continue

                updated = await connection.fetchrow(
                    """
                    update tcg.shopify_inventory_links
                    set synced_price_minor=$1,
                        last_synced_at=clock_timestamp(),
                        version=version+1
                    where id=$2
                      and owner_id=$3
                      and version=$4
                    returning id,sync_state,synced_price_minor,last_synced_at,version
                    """,
                    target_price,
                    candidate["link_id"],
                    owner_id,
                    candidate["link_version"],
                )
                if updated is None:
                    results.append({
                        "inventory_id": candidate["inventory_id"],
                        "inventory_code": candidate["inventory_code"],
                        "status": "RETRY_REQUIRED",
                        "detail": "Shopify link changed before sync could be recorded",
                    })
                    continue

                results.append({
                    "inventory_id": candidate["inventory_id"],
                    "inventory_code": candidate["inventory_code"],
                    "status": "SYNCED",
                    "previous_price_minor": candidate["synced_price_minor"],
                    "synced_price_minor": target_price,
                    "link_version": updated["version"],
                })

    return jsonable_encoder({
        "candidate_count": len(candidates),
        "synced_count": sum(1 for item in results if item["status"] == "SYNCED"),
        "retry_required_count": sum(
            1 for item in results if item["status"] == "RETRY_REQUIRED"
        ),
        "failed_count": sum(
            1
            for item in results
            if item["status"] in {"SHOPIFY_ERROR", "SHOPIFY_MISMATCH"}
        ),
        "results": results,
    })


async def publish_inventory_to_shopify(
    connection: asyncpg.Connection,
    *,
    inventory_id: UUID,
    owner_id: UUID,
    expected_version: int,
    actor_user_id: UUID | None,
    automation_event_id: UUID | None,
    request_id: str,
    test_mode: bool,
    client: ShopifyAdminClient | None = None,
) -> dict:
    """Publish one physical inventory unit through the deterministic Shopify path.

    Both Founder HQ test publishing and signed automation commands use this
    service. PostgreSQL remains the ownership/source-of-truth boundary; Shopify
    is a projection. The advisory lock prevents duplicate concurrent remote
    products for the same physical inventory item.
    """

    if (actor_user_id is None) == (automation_event_id is None):
        raise ValueError("Exactly one Shopify publication actor is required")

    settings = get_settings()
    if not settings.shopify_location_gid or not settings.shopify_publication_gid:
        raise HTTPException(
            status_code=409,
            detail="Shopify location/publication is not configured",
        )

    shopify = client or _client()
    lock_key = f"shopify-publication:{inventory_id}"
    locked = await connection.fetchval(
        "select pg_try_advisory_lock(hashtextextended($1,0))",
        lock_key,
    )
    if not locked:
        raise HTTPException(
            status_code=503,
            detail={
                "message": "Shopify publication is already in progress",
                "retryable": True,
            },
        )

    remote_session = AsyncExitStack()
    try:
        in_transaction = getattr(connection, "is_in_transaction", None)
        if in_transaction is not None and in_transaction():
            # Request-path callers (quick sell, seller checks, seller channel
            # sync) hold one transaction across ~12 Shopify calls. The pool's
            # 10 s idle limit could kill it after the remote draft exists but
            # before the link row commits, leaving an orphan draft.
            await connection.execute("set local idle_in_transaction_session_timeout='60s'")
        session = getattr(shopify, "session", None)
        if session is not None:
            await remote_session.enter_async_context(session())
        context = await connection.fetchval(
            "select tcg.shopify_publication_context($1,$2)",
            inventory_id,
            owner_id,
        )
        if not isinstance(context, dict) or not isinstance(context.get("item"), dict):
            raise HTTPException(status_code=404, detail="Inventory item not found")

        # English display words for a Japanese printing's listing text (19 Dec 2026; switch off).
        item = (await english_display.attach_listing_text(connection, [context["item"]]))[0]
        existing = context.get("existing_link")
        if existing is not None and not isinstance(existing, dict):
            raise HTTPException(
                status_code=500,
                detail="Invalid Shopify inventory link state",
            )

        if existing is not None and existing["sync_state"] == "SOLD":
            raise HTTPException(
                status_code=409,
                detail="Sold Shopify inventory cannot be relisted",
            )
        if existing is not None and existing["sync_state"] == "PUBLISHED":
            if item.get("sale_intent") != "FOR_SALE":
                raise HTTPException(
                    status_code=409,
                    detail="Personal Collection inventory cannot remain published",
                )
            return jsonable_encoder({
                "status": "ALREADY_LINKED",
                "link": existing,
            })
        if existing is not None and existing["sync_state"] not in {
            "DRAFT",
            "ARCHIVED",
            "ERROR",
        }:
            raise HTTPException(
                status_code=409,
                detail="Shopify inventory link is not in a relistable state",
            )

        if int(item["version"]) != int(expected_version):
            raise HTTPException(
                status_code=409,
                detail={
                    "message": "Inventory item changed",
                    "current_version": item["version"],
                },
            )

        pooled_membership = context.get("pooled_membership")
        if pooled_membership is not None:
            raise HTTPException(
                status_code=409,
                detail="Inventory belongs to the marketplace listing/reservation system and cannot use single-item Shopify publication",
            )

        missing = _test_sync_missing(
            item,
            physical_photo_threshold_minor=settings.media_physical_photo_threshold_minor,
        )
        if missing:
            raise HTTPException(
                status_code=422,
                detail={
                    "message": "Inventory is not eligible for Shopify publication",
                    "missing": missing,
                },
            )

        # 3 Dec 2026: a copy whose ARCHIVED link belongs to a pooled (shared)
        # listing goes back on that listing (one more unit on the shared
        # variant), never as a single-copy product written over it. If the
        # pooled product no longer exists at Shopify, the copy is published
        # as its own listing below and its link is repointed (detached).
        relink_link: dict[str, Any] | None = None
        if not test_mode and is_archived_pool_link(existing):
            rejoined = await rejoin_archived_pool_member(
                connection,
                shopify,
                settings=settings,
                item=item,
                existing=existing,
                inventory_id=inventory_id,
                owner_id=owner_id,
                actor_user_id=actor_user_id,
                automation_event_id=automation_event_id,
                request_id=request_id,
            )
            if rejoined["status"] == POOL_PRODUCT_MISSING:
                relink_link = dict(rejoined["link"])
                existing = None
            else:
                if rejoined["status"] == "PUBLISHED_TO_POOL":
                    try:
                        rejoined["copy_group_sync"] = await sync_shopify_copy_group_metadata(
                            connection,
                            shopify,
                            catalogue_id=item["catalogue_id"],
                        )
                    except (ShopifyApiError, ValueError, RuntimeError) as exc:
                        logger.exception(
                            "Shopify copy-group metadata sync failed for catalogue %s",
                            item["catalogue_id"],
                        )
                        rejoined["copy_group_sync"] = {
                            "status": "ERROR",
                            "catalogue_id": str(item["catalogue_id"]),
                            "detail": type(exc).__name__,
                        }
                    if rejoined["pool"].get("reactivated"):
                        rejoined["google_channel"] = await sync_google_channel(
                            shopify, settings=settings, product_id=rejoined["pool"]["product_gid"],
                            withhold_reason=await google_withhold_reason(connection, [inventory_id]))
                    # A relisted card goes back on Whatnot too (a no-op if already there).
                    rejoined["whatnot_channel"] = await sync_whatnot_channel(
                        shopify, settings=settings, product_id=rejoined["pool"]["product_gid"])
                rejoined["inventory"] = {
                    "id": item["id"],
                    "inventory_code": item["inventory_code"],
                    "name": item["name"],
                    "store_price_minor": item["store_price_minor"],
                }
                return jsonable_encoder(rejoined)

        media_assets = context.get("media_assets")
        if not isinstance(media_assets, list):
            media_assets = []
        shipping_rows = context.get("shipping_profiles")
        if not isinstance(shipping_rows, list):
            shipping_rows = []
        shipping_profiles = {
            str(row.get("profile_key")): row
            for row in shipping_rows
            if isinstance(row, dict) and row.get("profile_key")
        }

        try:
            collections_by_title = await shopify.list_collections_by_title()
        except ShopifyApiError as exc:
            raise HTTPException(
                status_code=502,
                detail={
                    "message": "Could not verify Shopify collections",
                    "retryable": exc.retryable,
                },
            ) from exc
        collection_titles = set(collections_by_title)

        plan, launch = _launch_completeness(
            item,
            collection_titles=collection_titles,
            publication_configured=bool(settings.shopify_publication_gid),
            location_configured=bool(settings.shopify_location_gid),
            media_assets=media_assets,
            shipping_profiles=shipping_profiles,
            physical_photo_threshold_minor=settings.media_physical_photo_threshold_minor,
        )
        if not launch["complete"]:
            raise HTTPException(
                status_code=422,
                detail={
                    "message": (
                        "Shopify product is not launch-complete. "
                        "No remote product was created or published."
                    ),
                    "blockers": launch["blockers"],
                    "product_plan": plan,
                },
            )

        listing_key = (
            f"test:{inventory_id}" if test_mode else f"inventory:{inventory_id}"
        )
        remote, handle = await find_remote_listing(
            shopify,
            item=item,
            existing_product_gid=(
                str(existing["shopify_product_gid"])
                if existing is not None and existing.get("shopify_product_gid")
                else None
            ),
        )
        product_payload = product_create_input(plan, handle=handle)
        if (
            existing is not None
            and remote is None
            and not test_mode
            and existing.get("sync_state") == "ARCHIVED"
            and not existing.get("test_mode")
            and await relink_function_installed(connection)
            and await shopify.find_product_snapshot(str(existing["shopify_product_gid"])) is None
        ):
            # 3 Dec 2026: the archived copy's own Shopify product no longer
            # exists (Shopify answers product: null, not an error). Publish a
            # fresh single listing and repoint the link to it, audited
            # (tcg.relink_archived_shopify_link refuses if anything is still
            # live on the vanished product).
            relink_link = dict(existing)
            existing = None
        if existing is not None and remote is None:
            raise HTTPException(
                status_code=409,
                detail=(
                    "Existing Shopify link has no matching remote product; "
                    "repair is required before relisting"
                ),
            )
        if remote is not None:
            if (
                existing is not None
                and str(existing["shopify_product_gid"]) != str(remote.get("id") or "")
            ):
                raise HTTPException(
                    status_code=409,
                    detail="Existing Shopify link points to a different remote product",
                )
            metafield = remote.get("metafield")
            remote_inventory_code = (
                metafield.get("value") if isinstance(metafield, dict) else None
            )
            if remote_inventory_code != item["inventory_code"]:
                raise HTTPException(
                    status_code=409,
                    detail="The deterministic Shopify handle belongs to a different inventory item",
                )
            update_payload = dict(product_payload)
            if str(remote.get("handle") or "") != handle:
                # Plan 30: Shopify keeps a 301 from the old address to the new one.
                update_payload["redirectNewHandle"] = True
            product = await shopify.update_product(
                product_id=str(remote["id"]),
                product=update_payload,
            )
        else:
            product = await shopify.create_product(product_payload)

        product_id = str(product.get("id") or "")
        if not product_id:
            raise HTTPException(status_code=502, detail="Shopify product ID is missing")

        variants = product.get("variants")
        nodes = variants.get("nodes") if isinstance(variants, dict) else None
        if (
            not isinstance(nodes, list)
            or len(nodes) != 1
            or not isinstance(nodes[0], dict)
        ):
            raise HTTPException(
                status_code=502,
                detail="Shopify product must have exactly one variant",
            )
        variant = nodes[0]
        variant_id = str(variant.get("id") or "")
        if not variant_id:
            raise HTTPException(status_code=502, detail="Shopify variant ID is missing")
        if (
            existing is not None
            and str(existing["shopify_variant_gid"]) != variant_id
        ):
            raise HTTPException(
                status_code=409,
                detail="Existing Shopify link points to a different variant",
            )

        for collection_title in plan["requiredCollections"]:
            collection = collections_by_title.get(collection_title)
            if not isinstance(collection, dict) or not collection.get("id"):
                raise HTTPException(
                    status_code=409,
                    detail=f"Required Shopify collection is missing: {collection_title}",
                )
            # Shopify manages smart-collection membership from product rules.
            # Manual assignment is rejected even when the product already
            # belongs. Both draft/final readbacks below still require membership.
            if not collection.get("automated"):
                await shopify.add_product_to_collection(
                    collection_id=str(collection["id"]),
                    product_id=product_id,
                )

        media_file_ids = set(launch["mediaReadiness"].get("shopifyFileIds") or [])
        # Owner decision 5 Dec 2026: a slab's grader photo is its first picture, the stock picture
        # second. Those are attached in the resolver's order and the first is made the main picture;
        # every other listing keeps the previous attach order.
        grader_first = launch["mediaReadiness"].get("resolutionSource") == OFFICIAL_GRADER_PHOTO
        ordered_file_ids = (list(dict.fromkeys(launch["mediaReadiness"].get("shopifyFileIds") or []))
                            if grader_first else sorted(media_file_ids))
        for file_id in ordered_file_ids:
            await shopify.attach_file_to_product(
                file_id=file_id,
                product_id=product_id,
            )
        if (
            remote is not None
            and media_file_ids
            and str(remote.get("status") or "").upper() != "ACTIVE"
        ):
            # 3 Dec 2026 (Pikachu 58): a relisted copy's own product still
            # carried the picture it was first listed with. The approved
            # selection is the whole gallery, so verification refused it
            # ("remote media", 502) on every retry. Take pictures that are no
            # longer approved off this copy's own not-live product (the file
            # stays in Shopify Files); verification below still requires the
            # gallery to be exactly the approved set.
            stale = [
                media["id"]
                for media in await shopify.product_media_images(product_id)
                if media["id"] not in media_file_ids
            ]
            for file_id in stale:
                await shopify.detach_file_from_product(
                    file_id=file_id,
                    product_id=product_id,
                )
            if stale:
                logger.info(
                    "SHOPIFY_STALE_MEDIA_REMOVED inventory_id=%s product=%s count=%s",
                    inventory_id, product_id, len(stale),
                )
        if grader_first and ordered_file_ids:
            current = [media["id"] for media in await shopify.product_media_images(product_id)]
            if current and current[0] != ordered_file_ids[0]:
                await shopify.move_product_media_first(product_id=product_id, media_id=ordered_file_ids[0])

        updated_variant = await shopify.update_variant(
            product_id=product_id,
            variant_id=variant_id,
            price=_money(int(item["store_price_minor"])),
            sku=str(item["inventory_code"]),
            cost=_money(int(item["acquisition_cost_minor"])) if item["acquisition_cost_minor"] is not None else None,
            shipping_spec=launch["shippingSpec"],
        )
        inventory_item = updated_variant.get("inventoryItem")
        if not isinstance(inventory_item, dict) or not inventory_item.get("id"):
            raise HTTPException(
                status_code=502,
                detail="Shopify inventory item ID is missing",
            )
        inventory_item_id = str(inventory_item["id"])
        if (
            existing is not None
            and str(existing["shopify_inventory_item_gid"]) != inventory_item_id
        ):
            raise HTTPException(
                status_code=409,
                detail="Existing Shopify link points to a different inventory item",
            )

        await shopify.activate_inventory(
            inventory_item_id=inventory_item_id,
            location_id=settings.shopify_location_gid,
            idempotency_key=f"activate-{inventory_id}",
        )
        await shopify.set_inventory_quantity(
            inventory_item_id=inventory_item_id,
            location_id=settings.shopify_location_gid,
            quantity=1,
            idempotency_key=f"quantity-{inventory_id}-{item['version']}",
        )

        draft_snapshot = await shopify.get_product_snapshot(product_id)
        draft_verification = verify_remote_product(
            plan,
            draft_snapshot,
            expected_price=_money(int(item["store_price_minor"])),
            expected_sku=str(item["inventory_code"]),
            expected_collection_titles=set(plan["requiredCollections"]),
            expected_media_file_ids=media_file_ids,
            expected_quantity=1,
            expected_status="DRAFT",
            expected_shipping_spec=launch["shippingSpec"],
        )
        if not draft_verification["complete"]:
            raise HTTPException(
                status_code=502,
                detail={
                    "message": (
                        "Shopify draft did not match the Drop Rate product plan. "
                        "Product remains unpublished."
                    ),
                    "blockers": draft_verification["blockers"],
                },
            )

        if relink_link is not None:
            # The pooled product, or this copy's own archived product, is
            # gone: the archived link now points at the new single-copy draft
            # (audited, and refused if any copy is still live on the
            # vanished product).
            link = await connection.fetchval(
                """
                select tcg.relink_archived_shopify_link(
                    $1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16
                )
                """,
                inventory_id,
                owner_id,
                int(item["version"]),
                actor_user_id,
                automation_event_id,
                request_id,
                UUID(str(relink_link["id"])),
                int(relink_link["version"]),
                settings.shopify_shop_domain,
                product_id,
                variant_id,
                inventory_item_id,
                settings.shopify_location_gid,
                settings.shopify_publication_gid,
                str(item["inventory_code"]),
                int(item["store_price_minor"]),
            )
            if isinstance(link, str):
                link = json.loads(link)
        else:
            link = await connection.fetchval(
                """
                select tcg.save_shopify_inventory_draft(
                    $1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16
                )
                """,
                inventory_id,
                owner_id,
                int(item["version"]),
                actor_user_id,
                automation_event_id,
                request_id,
                listing_key,
                settings.shopify_shop_domain,
                product_id,
                variant_id,
                inventory_item_id,
                settings.shopify_location_gid,
                settings.shopify_publication_gid,
                str(item["inventory_code"]),
                int(item["store_price_minor"]),
                test_mode,
            )
        if not isinstance(link, dict):
            raise HTTPException(
                status_code=500,
                detail="Shopify draft link was not persisted",
            )

        if not test_mode:
            joined = await join_existing_raw_pool(
                connection,
                shopify,
                settings=settings,
                item=item,
                inventory_id=inventory_id,
                owner_id=owner_id,
                actor_user_id=actor_user_id,
                automation_event_id=automation_event_id,
                request_id=request_id,
                draft_product_id=product_id,
                draft_inventory_item_id=inventory_item_id,
            )
            if joined is not None:
                try:
                    joined["copy_group_sync"] = await sync_shopify_copy_group_metadata(
                        connection,
                        shopify,
                        catalogue_id=item["catalogue_id"],
                    )
                except (ShopifyApiError, ValueError, RuntimeError) as exc:
                    logger.exception(
                        "Shopify copy-group metadata sync failed for catalogue %s",
                        item["catalogue_id"],
                    )
                    joined["copy_group_sync"] = {
                        "status": "ERROR",
                        "catalogue_id": str(item["catalogue_id"]),
                        "detail": type(exc).__name__,
                    }
                joined["inventory"] = {
                    "id": item["id"],
                    "inventory_code": item["inventory_code"],
                    "name": item["name"],
                    "store_price_minor": item["store_price_minor"],
                }
                joined["remote_verification"] = {"draft": draft_verification}
                # The shared listing may predate the Whatnot channel: make sure it is on it.
                pool_product = (joined.get("pool") or {}).get("product_gid")
                if pool_product:
                    joined["whatnot_channel"] = await sync_whatnot_channel(
                        shopify, settings=settings, product_id=str(pool_product))
                return jsonable_encoder(joined)

        await shopify.set_product_status(product_id=product_id, status="ACTIVE")
        await shopify.publish_product(
            product_id=product_id,
            publication_id=settings.shopify_publication_gid,
        )

        final_snapshot = await shopify.get_product_snapshot(product_id)
        final_verification = verify_remote_product(
            plan,
            final_snapshot,
            expected_price=_money(int(item["store_price_minor"])),
            expected_sku=str(item["inventory_code"]),
            expected_collection_titles=set(plan["requiredCollections"]),
            expected_media_file_ids=media_file_ids,
            expected_quantity=1,
            expected_status="ACTIVE",
            expected_shipping_spec=launch["shippingSpec"],
        )
        published = await shopify.product_published_on_publication(
            product_id=product_id,
            publication_id=settings.shopify_publication_gid,
        )
        if not final_verification["complete"] or not published:
            try:
                await shopify.set_product_status(product_id=product_id, status="DRAFT")
            except ShopifyApiError:
                pass
            blockers = list(final_verification["blockers"])
            if not published:
                blockers.append("remote publication")
            raise HTTPException(
                status_code=502,
                detail={
                    "message": (
                        "Shopify publication verification failed. "
                        "Product was forced back to DRAFT."
                    ),
                    "blockers": list(dict.fromkeys(blockers)),
                },
            )

        try:
            link = await connection.fetchval(
                """
                select tcg.mark_shopify_inventory_published(
                    $1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11
                )
                """,
                inventory_id,
                owner_id,
                int(item["version"]),
                actor_user_id,
                automation_event_id,
                request_id,
                product_id,
                variant_id,
                inventory_item_id,
                int(item["store_price_minor"]),
                test_mode,
            )
        except asyncpg.PostgresError:
            try:
                await shopify.set_product_status(product_id=product_id, status="DRAFT")
            except ShopifyApiError:
                pass
            raise
        if not isinstance(link, dict):
            try:
                await shopify.set_product_status(product_id=product_id, status="DRAFT")
            except ShopifyApiError:
                pass
            raise HTTPException(
                status_code=500,
                detail="Shopify publication link was not finalized",
            )

        copy_group_sync: dict[str, Any]
        try:
            copy_group_sync = await sync_shopify_copy_group_metadata(
                connection,
                shopify,
                catalogue_id=item["catalogue_id"],
            )
        except (ShopifyApiError, ValueError, RuntimeError) as exc:
            logger.exception(
                "Shopify copy-group metadata sync failed for catalogue %s",
                item["catalogue_id"],
            )
            copy_group_sync = {
                "status": "ERROR",
                "catalogue_id": str(item["catalogue_id"]),
                "detail": type(exc).__name__,
            }

        google_channel = (
            {"status": "SKIPPED_TEST_ITEM"}
            if test_mode
            else await sync_google_channel(
                shopify, settings=settings, product_id=product_id,
                withhold_reason=await google_withhold_reason(connection, [inventory_id]),
            )
        )
        # Whatnot's Shopify sales channel: after the shop publication, never undoing it.
        whatnot_channel = (
            {"status": "SKIPPED_TEST_ITEM"}
            if test_mode
            else await sync_whatnot_channel(shopify, settings=settings, product_id=product_id)
        )

        return jsonable_encoder({
            "status": "PUBLISHED_TEST_ITEM" if test_mode else "PUBLISHED",
            "inventory": {
                "id": item["id"],
                "inventory_code": item["inventory_code"],
                "name": item["name"],
                "store_price_minor": item["store_price_minor"],
            },
            "link": link,
            "product_plan": plan,
            "product_completeness": launch,
            "remote_verification": {
                "draft": draft_verification,
                "final": final_verification,
                "published_on_publication": published,
            },
            "copy_group_sync": copy_group_sync,
            "google_channel": google_channel,
            "whatnot_channel": whatnot_channel,
        })
    finally:
        await remote_session.aclose()
        await connection.fetchval(
            "select pg_advisory_unlock(hashtextextended($1,0))",
            lock_key,
        )


@router.post("/test-sync/{inventory_id}")
async def sync_one_test_item(
    inventory_id: UUID,
    payload: TestSyncRequest,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    settings = get_settings()
    if not settings.shopify_test_publish_enabled:
        raise HTTPException(
            status_code=409,
            detail="Shopify single-item test publishing is locked off",
        )
    if settings.shopify_publish_enabled:
        raise HTTPException(
            status_code=409,
            detail="Bulk Shopify publishing must remain disabled during test mode",
        )

    async with user_connection(
        request.app.state.db_pool, user.user_id, request.state.request_id
    ) as connection:
        owner = await _founder(connection)
        return await publish_inventory_to_shopify(
            connection,
            inventory_id=inventory_id,
            owner_id=owner["id"],
            expected_version=payload.version,
            actor_user_id=user.user_id,
            automation_event_id=None,
            request_id=request.state.request_id,
            test_mode=True,
        )

def _parse_order_lines(
    payload: dict[str, Any],
    *,
    event_label: str,
) -> tuple[str, list[dict[str, Any]], list[str]]:
    order_reference = str(payload.get("id") or "").strip()
    if not order_reference:
        raise ShopifyProcessingError("MISSING_ORDER_ID", f"Shopify {event_label} has no ID")
    if str(payload.get("currency") or "").upper() != "GBP":
        raise ShopifyProcessingError("CURRENCY_MISMATCH", "Only GBP Shopify orders are supported")

    line_items = payload.get("line_items")
    if not isinstance(line_items, list) or not line_items:
        raise ShopifyProcessingError(
            "MISSING_LINE_ITEMS",
            f"Shopify {event_label} has no line items",
        )

    line_specs: list[dict[str, Any]] = []
    variant_gids: list[str] = []
    for line in line_items:
        if not isinstance(line, dict):
            raise ShopifyProcessingError("INVALID_LINE_ITEM", "Shopify line item is invalid")
        line_reference = str(line.get("id") or "").strip()
        if not line_reference:
            raise ShopifyProcessingError("MISSING_LINE_ID", "Shopify line item has no ID")
        quantity = int(line.get("quantity") or 0)
        if quantity <= 0:
            raise ShopifyProcessingError("INVALID_QUANTITY", "Shopify line item quantity is invalid")
        variant_gid = _variant_gid(line.get("variant_id"))
        variant_gids.append(variant_gid)
        line_specs.append({
            "line": line,
            "line_reference": line_reference,
            "quantity": quantity,
            "variant_gid": variant_gid,
            "unit_price_minor": _minor(line.get("price"), field="line item price"),
            "discount_minor": _minor(line.get("total_discount"), field="line item discount"),
        })
    return order_reference, line_specs, variant_gids


async def _set_shopify_actor(
    connection: asyncpg.Connection,
    user_id: Any,
) -> None:
    # A webhook is Shopify acting, not the person who published the card.
    # Since sellers publish their own cards the link's creator can be a
    # non-admin seller (or null for automation-published links), so fall back
    # to the configured system admin instead of refusing the order: a refused
    # order leaves a sold card on sale with no ledger entry.
    candidates = [user_id, get_settings().catalogue_maintenance_actor_user_id]
    for candidate in candidates:
        if not candidate:
            continue
        await connection.execute(
            "select set_config('tcg.user_id',$1,true)",
            str(candidate),
        )
        if await connection.fetchval("select tcg.is_platform_admin()"):
            return
    raise ShopifyProcessingError(
        "SHOPIFY_ACTOR_NOT_ADMIN",
        "Managed Shopify processing requires a platform-admin actor",
    )


async def _resolve_order_scopes(
    connection: asyncpg.Connection,
    *,
    variant_gids: list[str],
) -> list[dict[str, Any]]:
    rows = await connection.fetch(
        """
        select distinct owner_id, created_by_user_id from (
            select owner_id, created_by_user_id
            from tcg.shopify_inventory_links
            where shopify_variant_gid=any($1::text[])
              and sync_state in ('PUBLISHED','SOLD','ARCHIVED','ERROR')
            union all
            -- A delayed pre-pool order must still identify its exact physical
            -- owner, even after the duplicate variant is archived at Shopify.
            select a.owner_id,a.created_by_user_id
            from tcg.shopify_variant_pool_aliases a
            join tcg.shopify_inventory_links sil
              on sil.inventory_id=a.inventory_id
             and sil.owner_id=a.owner_id
             and sil.shopify_variant_gid=a.pooled_variant_gid
             and sil.shopify_product_gid=a.pooled_product_gid
            where a.legacy_variant_gid=any($1::text[])
              and sil.sync_state in ('PUBLISHED','SOLD','ARCHIVED','ERROR')
        ) scoped
        order by owner_id, created_by_user_id
        """,
        variant_gids,
    )
    if not rows:
        raise ShopifyProcessingError(
            "OWNER_SCOPE_UNRESOLVED",
            "Shopify order does not resolve to managed Drop Rate inventory",
        )
    return [dict(row) for row in rows]


async def _select_order_units(
    connection: asyncpg.Connection,
    *,
    order_reference: str,
    line_specs: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    # Allocation rule, approved by the owner on 4 Dec 2026 ("sale ownership
    # allocation rule"): when several owners have the same card for sale
    # together (same printing, language, condition and price, so one pooled
    # Shopify product), the copy listed first sells first: copies are taken in
    # allocation_priority, linked_at, inventory_id order below. The sale and
    # its money go to that copy's owner, and a refund for a damaged card
    # reverses that same copy (_process_refund, by allocation_index). Proved by
    # tests/sale_ownership_postgres.py; do not change without the owner.
    selected_units: list[dict[str, Any]] = []
    for spec in line_specs:
        line = spec["line"]
        # Historic orders may have been placed immediately before a pool's
        # shared SKU was activated. Resolve the original SKU, even when the
        # original anchor kept its variant ID; never reassign that old sale to
        # another copy based only on current allocation order.
        sku=str(line.get("sku") or "").strip()
        legacy=[]
        if sku:
            legacy=await connection.fetch(
                """
                select
                  sil.*, a.legacy_variant_gid, a.legacy_product_gid,
                  a.legacy_sku,
                  i.inventory_code,i.status as inventory_status,
                  i.sale_intent,i.acquisition_cost_minor,i.store_price_minor,
                  i.version as inventory_version,i.source_record,
                  i.catalogue_id,i.language,i.seal_status,i.identity_confirmed,
                  p.product_type,p.name,p.set_name,p.variant,
                  p.language as catalogue_language,o.owner_type
                from tcg.shopify_variant_pool_aliases a
                join tcg.shopify_inventory_links sil
                  on sil.inventory_id=a.inventory_id
                 and sil.owner_id=a.owner_id
                 and sil.shopify_variant_gid=a.pooled_variant_gid
                 and sil.shopify_product_gid=a.pooled_product_gid
                join tcg.inventory_items i on i.id=sil.inventory_id
                join tcg.catalogue_products p on p.id=i.catalogue_id
                join tcg.owners o on o.id=i.owner_id
                where a.legacy_variant_gid=$1
                  and a.legacy_sku=$2
                  and sil.sync_state='PUBLISHED'
                  and (sil.reserved_order_reference is null
                       or sil.reserved_order_reference=$3)
                order by sil.allocation_priority,sil.linked_at,sil.inventory_id
                for update of sil, i
                """,
                spec["variant_gid"],sku,order_reference,
            )
        if legacy:
            links=[]
            for record in legacy:
                mapped=dict(record)
                mapped["shopify_variant_gid"]=mapped.pop("legacy_variant_gid")
                mapped["shopify_product_gid"]=mapped.pop("legacy_product_gid")
                mapped["sku"]=mapped.pop("legacy_sku")
                links.append(mapped)
        else:
            links = await connection.fetch(
                """
                select
                    sil.*, i.inventory_code, i.status as inventory_status,
                    i.sale_intent,
                    i.acquisition_cost_minor, i.store_price_minor, i.version as inventory_version,
                    i.source_record,i.catalogue_id,i.language,i.seal_status,i.identity_confirmed,
                    p.product_type,p.name,p.set_name,p.variant,p.language as catalogue_language,o.owner_type
                from tcg.shopify_inventory_links sil
                join tcg.inventory_items i on i.id=sil.inventory_id
                join tcg.catalogue_products p on p.id=i.catalogue_id
                join tcg.owners o on o.id=i.owner_id
                where sil.shopify_variant_gid=$1
                  and sil.sync_state='PUBLISHED'
                order by sil.allocation_priority, sil.linked_at, sil.inventory_id
                for update of sil, i
                """,
                spec["variant_gid"],
            )
        eligible = [
            link
            for link in links
            if (
                link["inventory_status"] == "APPROVED"
                and link["sale_intent"] == "FOR_SALE"
            )
            or (
                link["inventory_status"] == "RESERVED"
                and link["sale_intent"] == "FOR_SALE"
                and link["reserved_order_reference"] == order_reference
                and link["reserved_line_reference"] == spec["line_reference"]
            )
        ]
        if len(eligible) < spec["quantity"]:
            if any(link["inventory_status"] == "RESERVED" for link in links):
                raise ShopifyProcessingError(
                    "INVENTORY_RESERVED_OTHER_ORDER",
                    "Linked inventory is reserved for a different Shopify order",
                )
            raise ShopifyProcessingError(
                "INSUFFICIENT_LINKED_STOCK",
                "Shopify order exceeds Drop Rate linked stock",
            )
        for allocation_index, link in enumerate(eligible[:spec["quantity"]], start=1):
            # Owner decision 29 Nov 2026 (plan 16 A2): a sale at a price other
            # than the one last synced (eBay via Marketplace Connect, a manual
            # Shopify edit) is recorded at the price actually paid and flagged
            # for the founder, instead of refusing the order and leaving the
            # sold card on sale.
            price_mismatch = (
                {"paid_minor": spec["unit_price_minor"], "synced_minor": int(link["synced_price_minor"])}
                if spec["unit_price_minor"] != int(link["synced_price_minor"]) else None
            )
            sku = str(line.get("sku") or "").strip()
            if sku and sku != link["sku"]:
                raise ShopifyProcessingError("SKU_MISMATCH", "Shopify order SKU does not match Drop Rate")
            product_id = line.get("product_id")
            if product_id and not _product_gid_matches(link["shopify_product_gid"], product_id):
                raise ShopifyProcessingError("PRODUCT_MISMATCH", "Shopify product ID does not match Drop Rate")
            selected_units.append({
                "link": link,
                "owner_id": link["owner_id"],
                "created_by_user_id": link["created_by_user_id"],
                "line": line,
                "line_reference": spec["line_reference"],
                "allocation_index": allocation_index,
                "sale_price_minor": spec["unit_price_minor"],
                "line_discount_total": spec["discount_minor"],
                "line_quantity": spec["quantity"],
                "price_mismatch": price_mismatch,
            })
    return selected_units


async def _split_managed_lines(
    connection: asyncpg.Connection,
    line_specs: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """(managed specs, managed variant GIDs, unmanaged line references).

    A line is Drop Rate's when its variant has EVER been linked (any sync
    state, so a sold-out or archived card still counts and a double sale still
    fails loudly) or is a pool alias. Anything else in a mixed basket is not
    ours and is skipped rather than blocking the whole order (plan 16 A2).
    """

    variants = sorted({spec["variant_gid"] for spec in line_specs})
    managed = {
        row["variant"] for row in await connection.fetch(
            """
            select v as variant from unnest($1::text[]) v
            where exists(select 1 from tcg.shopify_inventory_links l where l.shopify_variant_gid=v)
               or exists(select 1 from tcg.shopify_variant_pool_aliases a where a.legacy_variant_gid=v)
            """,
            variants,
        )
    }
    kept = [spec for spec in line_specs if spec["variant_gid"] in managed]
    skipped = [spec["line_reference"] for spec in line_specs if spec["variant_gid"] not in managed]
    return kept, [spec["variant_gid"] for spec in kept], skipped


UNMANAGED_LINE_CODE = "SHOPIFY_UNMANAGED_ORDER_LINE"


async def flag_unmanaged_lines(
    connection: asyncpg.Connection,
    *,
    payload: dict[str, Any],
    order_reference: str,
    specs: list[dict[str, Any]],
    unmanaged: list[str],
    whole_order: bool,
) -> int:
    """One founder Action Required item per paid line Drop Rate does not manage. Never raises.

    Such a line (a product made by hand in Shopify, a listing created on
    another channel, anything without a Drop Rate link) cannot be credited to
    any owner. It used to be skipped silently; now the order and the line are
    recorded on the founder's item (product, SKU, quantity, price and the
    channel the order came from) and listed by the sale ownership report.
    Written in a savepoint as the configured system admin.
    """

    by_reference = {spec["line_reference"]: spec for spec in specs}
    origin_source = payload.get("source_name")
    origin_app = payload.get("app_id")
    order_number = str(payload.get("name") or payload.get("order_number") or "").strip() or order_reference
    flagged = 0
    for line_reference in unmanaged:
        spec = by_reference.get(line_reference)
        if spec is None:
            continue
        line = spec["line"]
        sku = str(line.get("sku") or "").strip() or None
        title = " ".join(str(line.get("title") or line.get("name") or "").split())[:200] or None
        logger.warning(
            "SHOPIFY_UNMANAGED_ORDER_LINE order=%s line=%s sku=%r product=%s variant=%s quantity=%s "
            "source_name=%r app_id=%s whole_order=%s",
            order_reference, line_reference, sku, line.get("product_id"), spec["variant_gid"],
            spec["quantity"], origin_source, origin_app, whole_order)
        try:
            async with connection.transaction():
                if whole_order:
                    # Nothing set the actor yet; a recorded order already runs as an admin.
                    await _set_shopify_actor(connection, None)
                await flag_order_for_founder(
                    connection,
                    code=UNMANAGED_LINE_CODE,
                    order_reference=order_reference,
                    dedupe_suffix=line_reference,
                    title=f"Shopify order {order_number}: a sold line Drop Rate does not manage"
                          + (f" (SKU {sku})" if sku else ""),
                    detail=("A buyer paid for something with no Drop Rate listing behind it (made by hand in "
                            "Shopify, or listed on another channel). No owner was credited and no stock "
                            "changed in Drop Rate." + (" No other line of this order is Drop Rate's either."
                                                       if whole_order else "")),
                    recommended_action=("Find who owns the item, then fulfil or refund it in Shopify. If it "
                                        "should be in Drop Rate, list it there so future sales are credited."),
                    metadata={"shopify_line_item_id": line_reference, "sku": sku, "title": title,
                              "shopify_product_id": str(line.get("product_id") or "") or None,
                              "shopify_variant_gid": spec["variant_gid"], "quantity": spec["quantity"],
                              "unit_price_minor": spec["unit_price_minor"], "order_number": order_number,
                              "origin_source_name": str(origin_source) if origin_source is not None else None,
                              "origin_app_id": str(origin_app) if origin_app is not None else None,
                              "whole_order": whole_order},
                )
            flagged += 1
        except Exception as exc:  # noqa: BLE001 - an alert must never stop the order being recorded
            logger.error("SHOPIFY_UNMANAGED_LINE_ALERT_FAILED order=%s line=%s type=%s",
                         order_reference, line_reference, type(exc).__name__)
    return flagged


def _order_entity_id(order_reference: str) -> UUID:
    return uuid5(NAMESPACE_URL, f"shopify-order:{order_reference}")


async def flag_order_for_founder(
    connection: asyncpg.Connection,
    *,
    code: str,
    order_reference: str,
    dedupe_suffix: str,
    title: str,
    detail: str,
    recommended_action: str,
    metadata: dict[str, Any],
    entity_id: UUID | None = None,
    severity: str = "HIGH",
) -> None:
    """Raise an Action Required item on the acting admin's own (founder) owner."""

    owner_id = await connection.fetchval(
        """select owner_id from tcg.owner_memberships
           where user_id=tcg.current_user_id() and active and role='PLATFORM_ADMIN'
             and tcg.is_platform_admin()
           order by created_at limit 1"""
    )
    if owner_id is None:
        raise ShopifyProcessingError("SHOPIFY_ACTOR_NOT_ADMIN", "Order alerts need a platform-admin actor")
    await upsert_action_required(
        connection,
        owner_id=owner_id,
        category="SHOPIFY",
        code=code,
        entity_type="ORDER",
        entity_id=entity_id or _order_entity_id(order_reference),
        dedupe_key=f"{code.lower()}:{order_reference}:{dedupe_suffix}",
        title=title,
        detail=detail,
        recommended_action=recommended_action,
        severity=severity,
        metadata={"shopify_order_id": order_reference, **metadata},
    )


FAILED_ORDER_MESSAGES = {
    "INSUFFICIENT_LINKED_STOCK": "Shopify sold more copies than Drop Rate has linked for this card.",
    "INVENTORY_RESERVED_OTHER_ORDER": "The card is already held for a different Shopify order.",
    "SKU_MISMATCH": "The Shopify SKU on the order does not match the card Drop Rate linked.",
    "PRODUCT_MISMATCH": "The Shopify product on the order does not match the card Drop Rate linked.",
}


async def alert_failed_order(connection: asyncpg.Connection, *, topic: str, payload: Any, code: str) -> None:
    """Best effort: raise a founder alert for an order webhook that could not be recorded.

    Runs in its own transaction as the configured system admin, after the
    failed processing transaction has rolled back. Never raises.
    """

    if code == "SHOPIFY_ACTOR_NOT_ADMIN" or not isinstance(payload, dict):
        return
    order_reference = str(payload.get("order_id") or payload.get("id") or "").strip()
    if not order_reference:
        return
    try:
        async with connection.transaction():
            await _set_shopify_actor(connection, None)
            await flag_order_for_founder(
                connection,
                code="SHOPIFY_ORDER_NOT_RECORDED",
                order_reference=order_reference,
                dedupe_suffix=f"{topic}:{code}",
                title=f"Shopify order {order_reference} could not be recorded ({topic})",
                detail=FAILED_ORDER_MESSAGES.get(
                    code, "Drop Rate refused this order update; Shopify will keep retrying for up to 48 hours."),
                recommended_action="Open the order in Shopify admin and check which card sold before it is sold twice.",
                metadata={"topic": topic, "error_code": code},
                severity="CRITICAL",
            )
    except Exception as exc:  # noqa: BLE001 - alerting must never mask the original failure
        logger.error("SHOPIFY_ORDER_ALERT_FAILED code=%s type=%s", code, type(exc).__name__)


async def _flag_negative_balance(
    connection: asyncpg.Connection,
    *,
    owner_id: UUID,
    order_reference: str,
    order_item_id: UUID,
    refund_minor: int,
) -> None:
    """Alert the founder when a refund after release leaves a seller owing money.

    The seller's next withdrawal is already blocked (requests are capped at the
    AVAILABLE balance minus open requests). Whether to chase or absorb small
    amounts is owner decision 5 (still open), so nothing is written off here.
    """

    available = await connection.fetchval(
        """select coalesce(sum(amount_minor) filter (where funds_status='AVAILABLE'),0)::bigint
           - coalesce((select sum(amount_minor) from tcg.payout_requests
                       where owner_id=$1 and status in ('REQUESTED','APPROVED')),0)::bigint
           from tcg.financial_ledger_entries where owner_id=$1""",
        owner_id,
    )
    if int(available or 0) >= 0:
        return
    await flag_order_for_founder(
        connection,
        code="SELLER_BALANCE_NEGATIVE",
        order_reference=order_reference,
        dedupe_suffix=f"negative:{order_item_id}",
        title=f"A refund left a seller owing £{-int(available) / 100:.2f}",
        detail=(
            f"A £{refund_minor / 100:.2f} refund arrived after this card's money was released to the seller. "
            "Their withdrawals are blocked until the balance is back above zero."
        ),
        recommended_action="Decide whether to recover the amount from the seller or absorb it.",
        metadata={"owner_id": str(owner_id), "order_item_id": str(order_item_id),
                  "available_minor": int(available), "refund_minor": refund_minor},
    )


async def _reservation_transition(connection: asyncpg.Connection, sql: str, *args: Any) -> Any:
    """Run one APPROVED<->RESERVED->SOLD status change the reservation guard allows.

    ``tcg.protect_reserved_inventory`` (the ``inventory_reserved_guard``
    trigger) refuses any move into or out of RESERVED unless
    ``tcg.allow_reserved_transition`` is on, and even then only a pure
    status+version change. The Shopify order path never set it, so a normal
    ``orders/create`` (before ``orders/paid``) failed in the database. Switch
    it on for exactly this statement, transaction-local, and back off. (If the
    statement fails the transaction aborts and the local setting goes with
    it; resetting there would only mask the real error.)
    """

    await connection.execute("select set_config('tcg.allow_reserved_transition','on',true)")
    row = await connection.fetchrow(sql, *args)
    await connection.execute("select set_config('tcg.allow_reserved_transition','off',true)")
    return row


async def process_shopify_webhook(
    connection: asyncpg.Connection,
    *,
    topic: str,
    payload: dict[str, Any],
    webhook_id: str,
) -> dict[str, Any]:
    if topic == "orders/create":
        return await _process_created_order(connection, payload=payload)
    if topic == "orders/paid":
        return await _process_paid_order(connection, payload=payload, webhook_id=webhook_id)
    if topic == "refunds/create":
        return await _process_refund(connection, payload=payload, webhook_id=webhook_id)
    if topic == "orders/cancelled":
        return await _process_cancelled_order(connection, payload=payload)
    if topic == "app/uninstalled":
        return {"status": "PROCESSED", "action": "APP_UNINSTALLED_RECORDED"}
    return {"status": "IGNORED", "action": "UNSUPPORTED_TOPIC"}


async def _process_created_order(
    connection: asyncpg.Connection,
    *,
    payload: dict[str, Any],
) -> dict[str, Any]:
    order_reference, line_specs, variant_gids = _parse_order_lines(
        payload,
        event_label="created order",
    )
    line_specs, variant_gids, unmanaged_lines = await _split_managed_lines(connection, line_specs)
    if not line_specs:
        return {"status": "IGNORED", "action": "UNMANAGED_ORDER", "order_reference": order_reference}

    cancellation_seen = await connection.fetchval(
        """
        select exists(
          select 1
          from tcg.shopify_webhook_events
          where topic='orders/cancelled'
            and resource_id=$1
            and status in ('RECEIVED','PROCESSED','FAILED')
        )
        """,
        order_reference,
    )
    if cancellation_seen:
        return {
            "status": "PROCESSED",
            "action": "ORDER_ALREADY_CANCELLED",
            "order_reference": order_reference,
        }

    scopes = await _resolve_order_scopes(connection, variant_gids=variant_gids)
    actor_user_id = scopes[0]["created_by_user_id"]
    await _set_shopify_actor(connection, actor_user_id)

    existing = await connection.fetchrow(
        "select id,status from tcg.orders where source='SHOPIFY' and source_reference=$1",
        order_reference,
    )
    if existing is not None:
        existing_items = await connection.fetch(
            """
            select oi.inventory_id
            from tcg.order_items oi
            where oi.order_id=$1
            order by oi.created_at,oi.id
            """,
            existing["id"],
        )
        return {
            "status": "PROCESSED",
            "action": "ORDER_ALREADY_FINALIZED",
            "order_id": str(existing["id"]),
            "items": [
                {"inventory_id": str(row["inventory_id"])}
                for row in existing_items
            ],
        }

    reservations = await connection.fetch(
        """
        select
          sil.inventory_id,sil.reserved_line_reference,
          i.status as inventory_status
        from tcg.shopify_inventory_links sil
        join tcg.inventory_items i on i.id=sil.inventory_id
        where sil.reserved_order_reference=$1
        order by sil.allocation_priority,sil.inventory_id
        for update of sil,i
        """,
        order_reference,
    )
    if reservations:
        expected_count = sum(spec["quantity"] for spec in line_specs)
        if len(reservations) != expected_count:
            raise ShopifyProcessingError(
                "PENDING_RESERVATION_MISMATCH",
                "Pending Shopify reservation count does not match the order",
            )
        expected_lines: dict[str, int] = {}
        for spec in line_specs:
            expected_lines[spec["line_reference"]] = (
                expected_lines.get(spec["line_reference"], 0) + spec["quantity"]
            )
        actual_lines: dict[str, int] = {}
        for reservation in reservations:
            if reservation["inventory_status"] != "RESERVED":
                raise ShopifyProcessingError(
                    "RESERVATION_STATE_MISMATCH",
                    "Shopify reservation is not backed by RESERVED inventory",
                )
            line_reference = str(reservation["reserved_line_reference"] or "")
            actual_lines[line_reference] = actual_lines.get(line_reference, 0) + 1
        if actual_lines != expected_lines:
            raise ShopifyProcessingError(
                "PENDING_RESERVATION_MISMATCH",
                "Pending Shopify reservation lines do not match the order",
            )
        return {
            "status": "PROCESSED",
            "action": "PENDING_ORDER_ALREADY_RESERVED",
            "order_reference": order_reference,
            "items": [
                {"inventory_id": str(row["inventory_id"])}
                for row in reservations
            ],
        }

    selected_units = await _select_order_units(
        connection,
        order_reference=order_reference,
        line_specs=line_specs,
    )

    reserved: list[dict[str, str]] = []
    for unit in selected_units:
        link = unit["link"]
        if link["inventory_status"] != "APPROVED":
            raise ShopifyProcessingError(
                "RESERVATION_STATE_MISMATCH",
                "New Shopify order can only reserve APPROVED inventory",
            )
        inventory = await _reservation_transition(
            connection,
            """
            update tcg.inventory_items
            set status='RESERVED',version=version+1,updated_at=now()
            where id=$1 and owner_id=$2 and status='APPROVED'
              and sale_intent='FOR_SALE'
            returning id,inventory_code
            """,
            link["inventory_id"], unit["owner_id"],
        )
        if inventory is None:
            raise ShopifyProcessingError(
                "INVENTORY_CHANGED",
                "Inventory changed while reserving Shopify order",
            )
        linked = await connection.fetchrow(
            """
            update tcg.shopify_inventory_links
            set reserved_order_reference=$2,
                reserved_line_reference=$3,
                reserved_at=clock_timestamp(),
                version=version+1
            where id=$1 and reserved_order_reference is null
            returning id
            """,
            link["id"], order_reference, unit["line_reference"],
        )
        if linked is None:
            raise ShopifyProcessingError(
                "RESERVATION_LINK_CHANGED",
                "Shopify inventory link changed while reserving order",
            )
        reserved.append({
            "inventory_id": str(link["inventory_id"]),
            "inventory_code": str(inventory["inventory_code"]),
        })

    return {
        "status": "PROCESSED",
        "action": "PENDING_ORDER_RESERVED",
        "order_reference": order_reference,
        "items": reserved,
    }


async def _process_paid_order(
    connection: asyncpg.Connection,
    *,
    payload: dict[str, Any],
    webhook_id: str,
) -> dict[str, Any]:
    order_reference, line_specs, variant_gids = _parse_order_lines(
        payload,
        event_label="paid order",
    )
    all_specs = list(line_specs)
    line_specs, variant_gids, unmanaged_lines = await _split_managed_lines(connection, line_specs)
    if not line_specs:
        # Not a single line Drop Rate manages: no order is recorded and nobody is
        # credited, but the sale is never silent (owner requirement, 4 Dec 2026).
        await flag_unmanaged_lines(connection, payload=payload, order_reference=order_reference,
                                   specs=all_specs, unmanaged=unmanaged_lines, whole_order=True)
        return {"status": "IGNORED", "action": "UNMANAGED_ORDER", "order_reference": order_reference,
                "unmanaged_lines": unmanaged_lines}

    scopes = await _resolve_order_scopes(connection, variant_gids=variant_gids)
    actor_user_id = scopes[0]["created_by_user_id"]
    await _set_shopify_actor(connection, actor_user_id)

    existing = await connection.fetchrow(
        "select id,status from tcg.orders where source='SHOPIFY' and source_reference=$1",
        order_reference,
    )
    if existing is not None:
        existing_items = await connection.fetch(
            """
            select oi.inventory_id
            from tcg.order_items oi
            where oi.order_id=$1
            order by oi.created_at,oi.id
            """,
            existing["id"],
        )
        return {
            "status": "PROCESSED",
            "action": "ORDER_ALREADY_RECORDED",
            "order_id": str(existing["id"]),
            "items": [
                {"inventory_id": str(row["inventory_id"])}
                for row in existing_items
            ],
        }

    selected_units = await _select_order_units(
        connection,
        order_reference=order_reference,
        line_specs=line_specs,
    )

    order_id = uuid4()
    placed_at = _parse_time(payload.get("processed_at") or payload.get("created_at"))
    order_number = str(payload.get("name") or payload.get("order_number") or "").strip() or None
    if await channel_ready(connection):
        # Where the buyer bought: WHATNOT only when the order's exact Shopify identifiers are in
        # tcg.sales_channel_identifiers (whatnot_shopify_channel.py); otherwise null, an ordinary order.
        sales_channel, origin = await channel_for_order(connection, payload, order_reference)
        await connection.execute(
            """
            insert into tcg.orders(id,source,source_reference,order_number,currency,status,placed_at,
                                   sales_channel,origin_source_name,origin_app_id)
            values($1,'SHOPIFY',$2,$3,'GBP','PAID',$4,$5,$6,$7)
            """,
            order_id, order_reference, order_number, placed_at,
            sales_channel, origin["source_name"], origin["app_id"],
        )
        # Not the Online Store and not a known channel (or a test order): recorded, so the card is
        # sold and cannot sell twice, but its money is held until a founder checks it.
        hold_code = origin_hold_code(origin, sales_channel, test=payload.get("test") is True)
        if hold_code is not None:
            await hold_order_origin(connection, code=hold_code, order_id=order_id,
                                    order_reference=order_reference, order_number=order_number, origin=origin)
    else:
        # Migration 20261204170000 not applied yet: recorded exactly as before.
        await connection.execute(
            """
            insert into tcg.orders(id,source,source_reference,order_number,currency,status,placed_at)
            values($1,'SHOPIFY',$2,$3,'GBP','PAID',$4)
            """,
            order_id, order_reference, order_number, placed_at,
        )

    discount_offsets: dict[str, list[int]] = {}
    for spec in line_specs:
        discount_offsets[spec["line_reference"]] = allocate_minor(
            spec["discount_minor"],
            [1] * spec["quantity"],
        )

    unit_weights: list[int] = []
    for unit in selected_units:
        discount = discount_offsets[unit["line_reference"]].pop(0)
        unit["discount_minor"] = discount
        unit_weights.append(max(unit["sale_price_minor"] - discount, 0))

    # Shopify shipping belongs to the platform, not the physical owner.
    # The checkout charge is recorded ONCE per order in an immutable,
    # platform-only account; sellers receive no SHIPPING_REVENUE entries.
    # Zero-paid free UK Tracked48 on >=£50 is automatically debited only
    # after the actual label cost is independently verified.
    try:
        shipping_snapshot = classify_shopify_shipping(
            payload, merchandise_minor=sum(unit_weights),
        )
    except ValueError as exc:
        raise ShopifyProcessingError(
            "SHIPPING_ACCOUNTING_INVALID",
            "Shopify delivery money cannot be verified",
        ) from exc
    await connection.execute(
        """
        insert into tcg.shopify_delivery_accounts(
          order_id,shopify_order_reference,customer_shipping_paid_minor,
          qualifying_merchandise_minor,delivery_service,destination_country,
          evidence_status,charge_policy,source_webhook_id
        ) values($1,$2,$3,$4,$5,$6,$7,$8,$9)
        """,
        order_id, order_reference,
        shipping_snapshot.customer_shipping_paid_minor,
        shipping_snapshot.qualifying_merchandise_minor,
        shipping_snapshot.delivery_service,
        shipping_snapshot.destination_country,
        shipping_snapshot.evidence_status,
        shipping_snapshot.charge_policy,
        webhook_id,
    )

    created = []
    for index, unit in enumerate(selected_units):
        link = unit["link"]
        owner_id = unit["owner_id"]
        user_id = unit["created_by_user_id"]
        order_item_id = uuid4()
        await connection.execute(
            """
            insert into tcg.order_items(
              id,order_id,inventory_id,owner_id,sale_price_minor,
              discount_minor,cost_basis_minor,sold_at
            ) values($1,$2,$3,$4,$5,$6,$7,$8)
            """,
            order_item_id, order_id, link["inventory_id"], owner_id,
            unit["sale_price_minor"], unit["discount_minor"],
            link["acquisition_cost_minor"], placed_at,
        )
        net_sale = unit["sale_price_minor"] - unit["discount_minor"]
        if net_sale:
            await connection.execute(
                """
                insert into tcg.financial_ledger_entries(
                  owner_id,order_id,order_item_id,entry_type,amount_minor,
                  currency,funds_status,source_key,occurred_at,notes
                ) values($1,$2,$3,'SALE_REVENUE',$4,'GBP','PENDING',$5,$6,$7)
                """,
                owner_id, order_id, order_item_id, net_sale,
                f"shopify:{order_reference}:{unit['line_reference']}:{unit['allocation_index']}:sale",
                placed_at,
                "Shopify gross line revenue; platform/payment fees are not yet settled.",
            )
        expected_status = link["inventory_status"]
        sold = await _reservation_transition(
            connection,
            """
            update tcg.inventory_items
            set status='SOLD',version=version+1,updated_at=now()
            where id=$1 and owner_id=$2 and status=$3
            returning id,inventory_code,status,version
            """,
            link["inventory_id"], owner_id, expected_status,
        )
        if sold is None:
            raise ShopifyProcessingError(
                "INVENTORY_CHANGED",
                "Inventory changed while recording Shopify sale",
            )
        await connection.execute(
            """
            update tcg.shopify_inventory_links
            set sync_state='SOLD',
                sold_at=$2,
                reserved_order_reference=null,
                reserved_line_reference=null,
                reserved_at=null,
                last_synced_at=clock_timestamp(),
                version=version+1
            where id=$1
            """,
            link["id"], placed_at,
        )
        await connection.execute(
            """
            insert into tcg.shopify_order_item_links(
              order_item_id,owner_id,created_by_user_id,shopify_order_id,
              shopify_line_item_id,shopify_variant_gid,allocation_index
            ) values($1,$2,$3,$4,$5,$6,$7)
            """,
            order_item_id, owner_id, user_id, order_reference,
            unit["line_reference"], link["shopify_variant_gid"],
            unit["allocation_index"],
        )
        if unit.get("price_mismatch"):
            paid = unit["price_mismatch"]["paid_minor"]
            synced = unit["price_mismatch"]["synced_minor"]
            await flag_order_for_founder(
                connection,
                code="SHOPIFY_ORDER_PRICE_MISMATCH",
                order_reference=order_reference,
                dedupe_suffix=f"{unit['line_reference']}:{unit['allocation_index']}",
                entity_id=order_id,
                title=f"{link['inventory_code']} sold for £{paid / 100:.2f}, listed at £{synced / 100:.2f}",
                detail=(
                    "The sale was recorded at the price the buyer paid. The price on Shopify "
                    "differed from the last price Drop Rate sent (for example an eBay sale through "
                    "Marketplace Connect, or a manual edit in Shopify)."
                ),
                recommended_action="Check the sale price and the seller's money for this order.",
                metadata={"shopify_line_item_id": unit["line_reference"], "inventory_id": str(link["inventory_id"]),
                          "order_item_id": str(order_item_id), "paid_minor": paid, "synced_minor": synced},
            )
        created.append({
            "order_item_id": str(order_item_id),
            "inventory_id": str(link["inventory_id"]),
            "inventory_code": link["inventory_code"],
            **({"price_mismatch": unit["price_mismatch"]} if unit.get("price_mismatch") else {}),
        })
    if unmanaged_lines:
        await flag_unmanaged_lines(connection, payload=payload, order_reference=order_reference,
                                   specs=all_specs, unmanaged=unmanaged_lines, whole_order=False)
    return {
        "status": "PROCESSED",
        "action": "PAID_ORDER_RECORDED",
        "order_id": str(order_id),
        "items": created,
        "unmanaged_lines": unmanaged_lines,
    }


async def _process_cancelled_order(
    connection: asyncpg.Connection,
    *,
    payload: dict[str, Any],
) -> dict[str, Any]:
    order_reference = str(payload.get("id") or "").strip()
    if not order_reference:
        raise ShopifyProcessingError("MISSING_ORDER_ID", "Shopify cancellation has no order ID")

    reservation_actor = await connection.fetchrow(
        """
        select created_by_user_id
        from tcg.shopify_inventory_links
        where reserved_order_reference=$1
        order by linked_at,id
        limit 1
        """,
        order_reference,
    )
    if reservation_actor is not None:
        await _set_shopify_actor(
            connection,
            reservation_actor["created_by_user_id"],
        )

    reservations = await connection.fetch(
        """
        select sil.*,i.status as inventory_status,i.inventory_code
        from tcg.shopify_inventory_links sil
        join tcg.inventory_items i on i.id=sil.inventory_id
        where sil.reserved_order_reference=$1
        order by sil.allocation_priority,sil.inventory_id
        for update of sil,i
        """,
        order_reference,
    )
    if reservations:
        for reservation in reservations:
            owner_id = reservation["owner_id"]
            if reservation["inventory_status"] != "RESERVED":
                raise ShopifyProcessingError(
                    "RESERVATION_STATE_MISMATCH",
                    "Reserved Shopify link is not backed by RESERVED inventory",
                )
            released = await _reservation_transition(
                connection,
                """
                update tcg.inventory_items
                set status='APPROVED',version=version+1,updated_at=now()
                where id=$1 and owner_id=$2 and status='RESERVED'
                returning id
                """,
                reservation["inventory_id"], owner_id,
            )
            if released is None:
                raise ShopifyProcessingError(
                    "INVENTORY_CHANGED",
                    "Inventory changed while releasing Shopify reservation",
                )
            await connection.execute(
                """
                update tcg.shopify_inventory_links
                set reserved_order_reference=null,
                    reserved_line_reference=null,
                    reserved_at=null,
                    version=version+1
                where id=$1 and reserved_order_reference=$2
                """,
                reservation["id"], order_reference,
            )
        return {
            "status": "PROCESSED",
            "action": "PENDING_ORDER_RELEASED",
            "order_reference": order_reference,
            "items": [
                {"inventory_id": str(row["inventory_id"])}
                for row in reservations
            ],
        }

    sold_bootstrap = await connection.fetchrow(
        """
        select owner_id,created_by_user_id
        from tcg.shopify_order_item_links
        where shopify_order_id=$1
        order by created_at
        limit 1
        """,
        order_reference,
    )
    if sold_bootstrap is not None:
        await _set_shopify_actor(
            connection,
            sold_bootstrap["created_by_user_id"],
        )
        row = await connection.fetchrow(
            """
            update tcg.orders set status='CANCELLED',updated_at=now()
            where source='SHOPIFY' and source_reference=$1
            returning id
            """,
            order_reference,
        )
        return {
            "status": "PROCESSED",
            "action": "ORDER_MARKED_CANCELLED" if row else "ORDER_NOT_FOUND",
            "order_id": str(row["id"]) if row else None,
        }

    line_items = payload.get("line_items")
    variant_gids: list[str] = []
    if isinstance(line_items, list):
        for line in line_items:
            if not isinstance(line, dict):
                continue
            try:
                variant_gids.append(_variant_gid(line.get("variant_id")))
            except ShopifyProcessingError:
                continue

    if variant_gids:
        managed = await connection.fetchval(
            """
            select exists(
              select 1
              from tcg.shopify_inventory_links
              where shopify_variant_gid=any($1::text[])
                and sync_state in ('PUBLISHED','SOLD','ARCHIVED','ERROR')
            )
            """,
            variant_gids,
        )
        if managed:
            return {
                "status": "PROCESSED",
                "action": "MANAGED_ORDER_CANCELLED_WITHOUT_RESERVATION",
                "order_reference": order_reference,
            }

    return {"status": "PROCESSED", "action": "UNMANAGED_ORDER_CANCELLATION"}


async def _process_refund(
    connection: asyncpg.Connection,
    *,
    payload: dict[str, Any],
    webhook_id: str,
) -> dict[str, Any]:
    refund_id = str(payload.get("id") or "").strip()
    order_reference = str(payload.get("order_id") or "").strip()
    if not refund_id or not order_reference:
        raise ShopifyProcessingError("INVALID_REFUND", "Shopify refund is missing an ID or order ID")
    refund_lines = payload.get("refund_line_items")
    if not isinstance(refund_lines, list):
        raise ShopifyProcessingError("INVALID_REFUND", "Shopify refund line items are invalid")
    shipping_refund_minor = _refund_shipping_minor(payload)

    bootstrap = await connection.fetchrow(
        """
        select owner_id,created_by_user_id
        from tcg.shopify_order_item_links
        where shopify_order_id=$1
        order by created_at
        limit 1
        """,
        order_reference,
    )
    if bootstrap is None:
        return {"status": "PROCESSED", "action": "UNMANAGED_ORDER_REFUND"}
    actor_user_id = bootstrap["created_by_user_id"]
    await _set_shopify_actor(connection, actor_user_id)

    order = await connection.fetchrow(
        """
        select id,status
        from tcg.orders
        where source='SHOPIFY' and source_reference=$1
        for update
        """,
        order_reference,
    )
    if order is None:
        raise ShopifyProcessingError(
            "ORDER_NOT_FOUND",
            "Managed Shopify refund has no matching Drop Rate order",
        )

    await connection.execute(
        """
        update tcg.order_item_reconciliations
        set fees_reconciled_at=null,
            fees_source=null,
            updated_at=clock_timestamp(),
            version=version+1
        where order_id=$1
          and fees_reconciled_at is not null
        """,
        order["id"],
    )

    occurred_at = _parse_time(payload.get("processed_at") or payload.get("created_at"))
    note = str(payload.get("note") or "").strip()
    created = []
    client: ShopifyAdminClient | None = None
    for refund_line in refund_lines:
        if not isinstance(refund_line, dict):
            raise ShopifyProcessingError("INVALID_REFUND_LINE", "Shopify refund line is invalid")
        line_item_id = str(refund_line.get("line_item_id") or "").strip()
        quantity = int(refund_line.get("quantity") or 0)
        if not line_item_id or quantity <= 0:
            raise ShopifyProcessingError("INVALID_REFUND_LINE", "Shopify refund line is incomplete")
        subtotal_minor = _minor(refund_line.get("subtotal"), field="refund subtotal")
        allocations = await connection.fetch(
            """
            select soil.*,oi.inventory_id,oi.net_sale_minor,oi.order_id,
                   coalesce((
                     select sum(re.amount_minor)
                     from tcg.refund_events re
                     where re.order_item_id=oi.id
                   ),0)::bigint as refunded_minor,
                   i.status as inventory_status,
                   sil.id as inventory_link_id,sil.shopify_inventory_item_gid,
                   sil.shopify_location_gid
            from tcg.shopify_order_item_links soil
            join tcg.order_items oi on oi.id=soil.order_item_id
            join tcg.inventory_items i on i.id=oi.inventory_id
            join tcg.shopify_inventory_links sil on sil.inventory_id=oi.inventory_id
            where soil.shopify_order_id=$1 and soil.shopify_line_item_id=$2
            order by soil.allocation_index
            for update of i,sil
            """,
            order_reference, line_item_id,
        )
        refundable_allocations = [
            allocation
            for allocation in allocations
            if int(allocation["refunded_minor"] or 0) < int(allocation["net_sale_minor"])
        ]
        if len(refundable_allocations) < quantity:
            raise ShopifyProcessingError(
                "REFUND_ALLOCATION_MISMATCH",
                "Refund quantity exceeds remaining Drop Rate allocation",
            )
        amounts = allocate_minor(subtotal_minor, [1] * quantity)
        for idx, allocation in enumerate(refundable_allocations[:quantity]):
            source_reference = (
                f"shopify:{refund_id}:{line_item_id}:{allocation['allocation_index']}"
            )
            duplicate = await connection.fetchval(
                """
                select exists(
                  select 1 from tcg.refund_events
                  where order_item_id=$1 and source_reference=$2
                )
                """,
                allocation["order_item_id"], source_reference,
            )
            if duplicate:
                continue
            restock_type = str(
                refund_line.get("restock_type") or "no_restock"
            ).casefold()
            return_to_stock = restock_type in {
                "return",
                "cancel",
                "legacy_restock",
            }
            amount_minor = amounts[idx]
            remaining_refundable_minor = (
                int(allocation["net_sale_minor"])
                - int(allocation["refunded_minor"] or 0)
            )
            if amount_minor > remaining_refundable_minor:
                raise ShopifyProcessingError(
                    "REFUND_EXCEEDS_ITEM_REVENUE",
                    "Refund allocation exceeds remaining item sale revenue",
                )
            if return_to_stock and amount_minor < remaining_refundable_minor:
                raise ShopifyProcessingError(
                    "PARTIAL_RESTOCK_REFUND",
                    "Restocking requires the full item sale value to be refunded",
                )
            await connection.execute(
                """
                insert into tcg.refund_events(
                  owner_id,order_id,order_item_id,inventory_id,source_reference,
                  amount_minor,currency,return_to_stock,reason,occurred_at
                ) values($1,$2,$3,$4,$5,$6,'GBP',$7,$8,$9)
                """,
                allocation["owner_id"], allocation["order_id"], allocation["order_item_id"],
                allocation["inventory_id"], source_reference, amount_minor,
                return_to_stock, note, occurred_at,
            )
            if amount_minor:
                # Plan 16 WP-C5: once this item's money was released (C3), a
                # refund must come off the seller's AVAILABLE balance, not
                # PENDING. Take the release's per-item lock first so a release
                # and a refund never interleave.
                await connection.execute(
                    "select pg_advisory_xact_lock(hashtext($1))", str(allocation["order_item_id"]))
                released = await connection.fetchval(
                    "select exists(select 1 from tcg.financial_ledger_entries where source_key=$1)",
                    release_keys(allocation["order_item_id"])[1],
                )
                await connection.execute(
                    """
                    insert into tcg.financial_ledger_entries(
                      owner_id,order_id,order_item_id,entry_type,amount_minor,
                      currency,funds_status,source_key,occurred_at,notes
                    ) values($1,$2,$3,'REFUND',$4,'GBP',$8,$5,$6,$7)
                    """,
                    allocation["owner_id"], allocation["order_id"], allocation["order_item_id"],
                    -amount_minor,
                    f"refund:{allocation['order_item_id']}:{source_reference}",
                    occurred_at, note, "AVAILABLE" if released else "PENDING",
                )
                if released:
                    await _flag_negative_balance(
                        connection, owner_id=allocation["owner_id"], order_reference=order_reference,
                        order_item_id=allocation["order_item_id"], refund_minor=amount_minor,
                    )
            if return_to_stock:
                if client is None:
                    client = _client()
                remaining_sellable_quantity = await connection.fetchval(
                    """
                    select count(*)::int
                    from tcg.shopify_inventory_links pool_link
                    join tcg.inventory_items pool_item
                      on pool_item.id=pool_link.inventory_id
                    where pool_link.shopify_variant_gid=$1
                      and pool_link.sync_state='PUBLISHED'
                      and pool_link.reserved_order_reference is null
                      and pool_link.reserved_line_reference is null
                      and pool_item.status='APPROVED'
                      and pool_item.sale_intent='FOR_SALE'
                    """,
                    allocation["shopify_variant_gid"],
                )
                await client.set_inventory_quantity(
                    inventory_item_id=allocation["shopify_inventory_item_gid"],
                    location_id=allocation["shopify_location_gid"],
                    quantity=int(remaining_sellable_quantity or 0),
                    idempotency_key=(
                        f"refund-restock-{refund_id}-{allocation['allocation_index']}"
                    ),
                )
                await connection.execute(
                    "select set_config('tcg.allow_sold_return','on',true)"
                )
                returned = await connection.fetchrow(
                    """
                    update tcg.inventory_items
                    set status='INSPECTION',version=version+1,updated_at=now()
                    where id=$1 and owner_id=$2 and status='SOLD'
                    returning id
                    """,
                    allocation["inventory_id"], allocation["owner_id"],
                )
                if returned is None:
                    raise ShopifyProcessingError(
                        "RETURN_STATE_MISMATCH",
                        "Returned inventory is not SOLD",
                    )
                await connection.execute(
                    """
                    update tcg.shopify_inventory_links
                    set sync_state='ARCHIVED',
                        last_synced_at=clock_timestamp(),
                        version=version+1
                    where id=$1
                    """,
                    allocation["inventory_link_id"],
                )
            created.append({
                "order_item_id": str(allocation["order_item_id"]),
                "amount_minor": amount_minor,
                "return_to_stock": return_to_stock,
            })

    shipping_created: list[dict[str, Any]] = []
    platform_delivery = None
    if shipping_refund_minor:
        platform_delivery = await connection.fetchrow(
            """
            select customer_shipping_paid_minor
            from tcg.shopify_delivery_accounts
            where order_id=$1
            """,  # no row lock: tcg_api may not lock this insert-only table; the order row locked above serialises refunds
            order["id"],
        )
        if platform_delivery is not None:
            existing_company_refund = await connection.fetchrow(
                """
                select amount_minor from tcg.shopify_delivery_refunds
                where shopify_refund_id=$1
                """,
                refund_id,
            )
            if existing_company_refund is not None:
                if int(existing_company_refund["amount_minor"]) != shipping_refund_minor:
                    raise ShopifyProcessingError(
                        "SHIPPING_REFUND_ID_CONFLICT",
                        "The same Shopify refund ID has a different delivery amount",
                    )
            else:
                already_refunded = await connection.fetchval(
                    """
                    select coalesce(sum(amount_minor),0)::bigint
                    from tcg.shopify_delivery_refunds
                    where order_id=$1
                    """,
                    order["id"],
                )
                if int(already_refunded or 0) + shipping_refund_minor > int(platform_delivery["customer_shipping_paid_minor"]):
                    raise ShopifyProcessingError(
                        "SHIPPING_REFUND_EXCEEDS_REVENUE",
                        "Shopify refunded more delivery money than the platform received",
                    )
                await connection.execute(
                    """
                    insert into tcg.shopify_delivery_refunds(
                      order_id,shopify_refund_id,amount_minor
                    ) values($1,$2,$3)
                    """,
                    order["id"], refund_id, shipping_refund_minor,
                )
            shipping_created.append({
                "platform_shipping_refund_minor": shipping_refund_minor,
            })

    # Historical orders have owner SHIPPING_REVENUE and matching owner
    # SHIPPING_REFUND entries. Preserve that audited legacy route; new
    # platform-funded orders must never debit sellers for buyer refunds.
    if shipping_refund_minor and platform_delivery is None:
        duplicate_shipping = await connection.fetchval(
            """
            select exists(
              select 1
              from tcg.financial_ledger_entries
              where order_id=$1
                and entry_type='SHIPPING_REFUND'
                and source_key like $2
            )
            """,
            order["id"], f"shopify:{refund_id}:shipping:%",
        )
        if not duplicate_shipping:
            shipping_rows = await connection.fetch(
                """
                select
                  oi.id as order_item_id,
                  oi.owner_id,
                  coalesce(
                    sum(le.amount_minor)
                      filter (where le.entry_type='SHIPPING_REVENUE'),
                    0
                  )::bigint as shipping_revenue_minor,
                  coalesce(
                    -sum(le.amount_minor)
                      filter (where le.entry_type='SHIPPING_REFUND'),
                    0
                  )::bigint as shipping_refunded_minor
                from tcg.order_items oi
                left join tcg.financial_ledger_entries le
                  on le.order_item_id=oi.id
                where oi.order_id=$1
                group by oi.id,oi.owner_id
                order by oi.id
                """,
                order["id"],
            )
            remaining_shipping = [
                max(
                    int(row["shipping_revenue_minor"] or 0)
                    - int(row["shipping_refunded_minor"] or 0),
                    0,
                )
                for row in shipping_rows
            ]
            remaining_total = sum(remaining_shipping)
            if shipping_refund_minor > remaining_total:
                raise ShopifyProcessingError(
                    "SHIPPING_REFUND_EXCEEDS_REVENUE",
                    "Shopify shipping refund exceeds remaining recorded shipping revenue",
                )
            if remaining_total <= 0:
                raise ShopifyProcessingError(
                    "SHIPPING_REFUND_WITHOUT_REVENUE",
                    "Shopify refunded shipping but Drop Rate has no refundable shipping revenue",
                )
            shipping_allocations = allocate_minor(
                shipping_refund_minor,
                remaining_shipping,
            )
            for row, amount_minor, capacity in zip(
                shipping_rows,
                shipping_allocations,
                remaining_shipping,
            ):
                if amount_minor <= 0:
                    continue
                if amount_minor > capacity:
                    raise ShopifyProcessingError(
                        "SHIPPING_REFUND_ALLOCATION_EXCEEDED",
                        "Shipping refund allocation exceeded recorded shipping revenue",
                    )
                source_key = (
                    f"shopify:{refund_id}:shipping:{row['order_item_id']}"
                )
                await connection.execute(
                    """
                    insert into tcg.financial_ledger_entries(
                      owner_id,order_id,order_item_id,entry_type,amount_minor,
                      currency,funds_status,source_key,occurred_at,notes
                    ) values($1,$2,$3,'SHIPPING_REFUND',$4,'GBP','PENDING',$5,$6,$7)
                    on conflict(source_key) do nothing
                    """,
                    row["owner_id"], order["id"], row["order_item_id"],
                    -amount_minor, source_key, occurred_at,
                    "Shopify shipping refund allocated against original shipping revenue.",
                )
                shipping_created.append({
                    "order_item_id": str(row["order_item_id"]),
                    "amount_minor": amount_minor,
                })

    gross_revenue = await connection.fetchval(
        """
        select coalesce(sum(amount_minor),0)::bigint
        from tcg.financial_ledger_entries
        where order_id=$1
          and entry_type in ('SALE_REVENUE','SHIPPING_REVENUE')
        """,
        order["id"],
    )
    total_refund = await connection.fetchval(
        """
        select coalesce(-sum(amount_minor),0)::bigint
        from tcg.financial_ledger_entries
        where order_id=$1
          and entry_type in ('REFUND','SHIPPING_REFUND')
        """,
        order["id"],
    )
    gross_revenue_minor = int(gross_revenue or 0)
    total_refund_minor = int(total_refund or 0)
    if total_refund_minor > gross_revenue_minor:
        raise ShopifyProcessingError(
            "REFUND_EXCEEDS_GROSS_REVENUE",
            "Recorded refunds exceed original Shopify gross revenue",
        )
    next_status = (
        "REFUNDED"
        if gross_revenue_minor > 0 and total_refund_minor >= gross_revenue_minor
        else "PARTIALLY_REFUNDED"
    )
    await connection.execute(
        "update tcg.orders set status=$2,updated_at=now() where id=$1",
        order["id"], next_status,
    )
    result = {
        "status": "PROCESSED",
        "action": "REFUND_RECORDED",
        "items": created,
        "shipping_refund_minor": shipping_refund_minor,
        "shipping_allocations": shipping_created,
    }
    # A Whatnot sale refunded in full gives its recorded Whatnot fee back (nothing for other orders).
    whatnot_fees = await reverse_whatnot_fees_after_refund(connection, order["id"])
    if whatnot_fees:
        result["whatnot_fees_reversed"] = whatnot_fees
    return result

