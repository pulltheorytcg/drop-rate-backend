from __future__ import annotations

import hashlib
import json
import re

import asyncpg
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field, model_validator

from . import english_display
from .slab_certificate_alerts import check_cross_account_certificate
from .slab_official_photo import prepare_listing_photos, save_official_slab_photo
from .access_control import require_owner_portal_request
from .auth import AuthenticatedUser, require_user
from .brands import brand_sql
from .inventory_display_groups import inventory_group_page
from .inventory_value_sort import inventory_value_page
from .inventory_collection_filters import (
    ACTIVE_COLLECTION_SQL, CollectionCategory, CollectionFormat, CollectionGrading, CollectionSort, ListingState, PUBLISHED_SQL,
    append_collection_filters, collection_facets, collection_order_sql, collection_state_counts,
)
from .db import user_connection
from .ebay_sealed_pricing import refresh_verified_sealed_ebay_market
from .grading_certificates import (
    CertificateProviderConfigurationError,
    CertificateProviderUpstreamError,
    lookup_grading_certificate,
    normalize_certificate_number,
    normalize_grading_provider,
)
from .physical_state import validate_physical_state
from .pricing import _recalculate_one
from .language import clean_language
from .recognition_games import SYSTEM_BY_GAME, collector_key
from .grading_worth import add_grading_checks, summary as grading_summary
from .whatnot_sales import channel_status as whatnot_channel_status
from .shopify_whatnot_channel import whatnot_publication_id
from .settings import get_settings
from . import slab_cert_verify
from .seller_inventory_policy import ebay_listing_scope_blocker
from .owner_inventory import add_reference_artwork
from .inventory_reference_values import add_shared_reference_values, reference_totals, recommended_totals, shared_owner_portfolio
from .drop_rate_estimate_display import add_to_inventory_items
from .inventory_market_movers import shared_weekly_movers
from .inventory_reference_media import add_shared_inventory_media
from .inventory_photo_readiness import photo_action_queue


router = APIRouter(prefix="/api/v1/owner", tags=["owner-portal"])
BRAND_SQL = brand_sql("p")
VISIBLE_STATUSES = ("DRAFT", "INSPECTION", "APPROVED", "RESERVED", "SOLD", "WITHDRAWN")
OWNER_SCAN_SOURCE = "OWNER_SCAN"
OWNER_GRADED_SCAN_SOURCE = "OWNER_GRADED_CERTIFICATE_SCAN"

# Scan test 4 Dec: a slab already in stock was refused with a bare 409 and the
# phone let the seller press Add again and again (twelve refusals). The answer is
# now one clear, final message with a stable code the scanner treats as "not
# saved, do not retry". Whose stock it is is named only when it is this owner's.
SLAB_ALREADY_IN_STOCK = "SLAB_ALREADY_IN_STOCK"


def slab_already_in_stock(existing: dict | None, owner_id: object) -> HTTPException:
    """The same seller adding the same slab twice (owner decision, 5 Dec 2026: another account's slab is
    never refused; duplicates across accounts are allowed and only alert the founders)."""
    code = (existing or {}).get("inventory_code")
    message = "This slab is already in Drop Rate stock in this collection" + (f" ({code})." if code else ".")
    return HTTPException(status_code=409, detail={"code": SLAB_ALREADY_IN_STOCK, "message": message})


EXISTING_CERTIFICATE_SQL = """
select i.owner_id, i.inventory_code
from tcg.inventory_items i
where i.grading_company is not null and i.certificate_number is not null
  -- 5 Dec 2026 (owner): only this seller's own active stock blocks a certificate; another account's
  -- never does, and a sold or withdrawn slab can be added again.
  and i.owner_id = $3
  and i.status in ('DRAFT', 'INSPECTION', 'APPROVED', 'RESERVED')
  and upper(btrim(i.grading_company)) = upper(btrim($1))
  and regexp_replace(btrim(i.certificate_number), '[[:space:]-]+', '', 'g')
      = regexp_replace(btrim($2), '[[:space:]-]+', '', 'g')
limit 1
"""
GAME_BY_SYSTEM = {system_code: game for game, system_code in SYSTEM_BY_GAME.items()}


class OwnerProfileUpdate(BaseModel):
    display_name: str = Field(min_length=1, max_length=120)
    username: str | None = Field(default=None, max_length=30)

    @model_validator(mode="after")
    def clean_profile(self) -> "OwnerProfileUpdate":
        self.display_name = self.display_name.strip()
        if not self.display_name:
            raise ValueError("Display name is required")
        username = (self.username or "").strip().lower()
        self.username = username or None
        if self.username is not None:
            if len(self.username) < 3:
                raise ValueError("Username must be at least 3 characters")
            if re.fullmatch(r"[a-z0-9][a-z0-9_]{2,29}", self.username) is None:
                raise ValueError(
                    "Username can only use lowercase letters, numbers and underscores and must start with a letter or number"
                )
        return self


class OwnerRecognitionIntakeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    recognition_run_id: UUID
    selected_catalogue_id: UUID
    condition: str | None = Field(default=None, max_length=80)
    seal_status: str | None = Field(default=None, max_length=20)
    grading_company: str | None = Field(default=None, max_length=40)
    grade: str | None = Field(default=None, max_length=40)
    certificate_number: str | None = Field(default=None, max_length=120)
    language: str | None = Field(default=None, max_length=80)

    @model_validator(mode="after")
    def validate_physical_details(self) -> "OwnerRecognitionIntakeRequest":
        self.condition = self.condition.strip() if self.condition else None
        self.seal_status = self.seal_status.strip().upper() if self.seal_status else None
        self.grading_company = self.grading_company.strip() if self.grading_company else None
        self.grade = self.grade.strip() if self.grade else None
        self.certificate_number = self.certificate_number.strip() if self.certificate_number else None
        self.language = self.language.strip() if self.language else None

        if (self.grading_company is None) != (self.grade is None):
            raise ValueError("grading_company and grade must both be set or both cleared")
        if self.certificate_number and not self.grading_company:
            raise ValueError("certificate_number requires grading_company and grade")
        if self.seal_status not in {None, "SEALED", "UNSEALED"}:
            raise ValueError("seal_status must be SEALED or UNSEALED")
        if self.seal_status and (
            self.condition is not None
            or self.grading_company is not None
            or self.grade is not None
            or self.certificate_number is not None
        ):
            raise ValueError("Sealed-product intake must not include card condition or grading fields")
        # Unknown raw condition is allowed in a collection, never guessed as Near Mint.
        # Type/grade conflicts are checked against the selected catalogue product.
        return self


class OwnerGradedCertificateIntakeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    selected_catalogue_id: UUID
    grading_company: str = Field(min_length=2, max_length=40)
    grade: str = Field(min_length=1, max_length=40)
    certificate_number: str = Field(min_length=1, max_length=120)
    language: str | None = Field(default=None, max_length=80)

    @model_validator(mode="after")
    def validate_graded_details(self) -> "OwnerGradedCertificateIntakeRequest":
        self.grading_company = self.grading_company.strip()
        self.grade = self.grade.strip()
        self.certificate_number = self.certificate_number.strip()
        self.language = self.language.strip() if self.language else None
        provider = normalize_grading_provider(self.grading_company)
        self.grading_company = provider.value
        self.certificate_number = normalize_certificate_number(
            provider,
            self.certificate_number,
        )
        return self


def _collection_language(supplied: str | None, catalogue_language: str | None) -> str | None:
    supplied_clean = clean_language(supplied)
    catalogue_clean = clean_language(catalogue_language)
    if supplied_clean and catalogue_clean and supplied_clean != catalogue_clean:
        raise HTTPException(422, "Language conflicts with the selected printing. Choose the correct language/version.")
    return supplied_clean or catalogue_clean


def _owner_graded_payload_hash(payload: OwnerGradedCertificateIntakeRequest) -> str:
    canonical = payload.model_dump(mode="json")
    return hashlib.sha256(
        json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _normalized_card_number(value: object | None) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", str(value or "")).casefold()


def _owner_scan_payload_hash(payload: OwnerRecognitionIntakeRequest) -> str:
    canonical = payload.model_dump(mode="json")
    return hashlib.sha256(
        json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


SCAN_SIGNED_NOTE = "Signed: a handwritten signature was seen on the scan photo. Check it before listing."


def _scan_saw_signature(risk_flags: object) -> bool:
    """Video review 4 Dec: about 12 signed cards were scanned and the SIGNED_MARKER the
    reader set (recognition_printing_order) was lost on save. It is kept on the item."""
    if isinstance(risk_flags, str):
        try:
            risk_flags = json.loads(risk_flags)
        except json.JSONDecodeError:
            return False
    return isinstance(risk_flags, list) and "SIGNED_MARKER" in risk_flags


def _owner_scan_inventory_payload(row: object, catalogue: object, *, replayed: bool, valuation: dict | None = None, valuation_error: str | None = None) -> dict:
    inventory = dict(row)
    catalogue_row = dict(catalogue)
    recommended = inventory.get("recommended_retail_minor")
    store_price = inventory.get("store_price_minor")
    has_valuation = (
        valuation is not None
        or inventory.get("market_value_minor") is not None
        or recommended is not None
        or store_price is not None
    )
    return {
        "inventory": {
            "id": inventory.get("id"),
            "version": inventory.get("version"),
            "inventory_code": inventory.get("inventory_code"),
            "catalogue_id": inventory.get("catalogue_id"),
            "status": inventory.get("status"),
            "sale_intent": inventory.get("sale_intent"),
            "condition": inventory.get("condition"),
            "seal_status": inventory.get("seal_status"),
            "grading_company": inventory.get("grading_company"),
            "grade": inventory.get("grade"),
            "certificate_number": inventory.get("certificate_number"),
            "language": inventory.get("language"),
            "signed_seen_by_scan": inventory.get("notes") == SCAN_SIGNED_NOTE,
            "notes": inventory.get("notes"),
            "identity_confirmed": bool(inventory.get("identity_confirmed")),
            "market_value_minor": inventory.get("market_value_minor"),
            "recommended_retail_minor": recommended,
            "store_price_minor": store_price,
            "store_value_minor": store_price if store_price is not None else recommended,
            "pricing_updated_at": inventory.get("pricing_updated_at"),
            "created_at": inventory.get("created_at"),
            "updated_at": inventory.get("updated_at"),
        },
        "catalogue": {
            "id": catalogue_row.get("id"),
            "product_type": catalogue_row.get("product_type"),
            "game": catalogue_row.get("game"),
            "name": catalogue_row.get("name"),
            "set_name": catalogue_row.get("set_name"),
            "card_number": catalogue_row.get("card_number"),
            "variant": catalogue_row.get("variant"),
            "rarity": catalogue_row.get("rarity"),
            "language": catalogue_row.get("language"),
        },
        "identity_status": (
            "VERIFIED_CANONICAL_IDENTITY"
            if bool(inventory.get("identity_confirmed"))
            else "SELLER_CONFIRMED_PENDING_DROP_RATE_VERIFICATION"
        ),
        "valuation": {
            "status": "CALCULATED" if has_valuation else "UNAVAILABLE",
            "snapshot": valuation.get("snapshot") if valuation is not None else None,
            "detail": valuation_error,
        },
        "replayed": replayed,
    }


@router.get("/profile")
async def owner_profile(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    access: Annotated[dict, Depends(require_owner_portal_request)],
) -> dict:
    owner_id = access["owner_id"]
    async with user_connection(
        request.app.state.db_pool,
        user.user_id,
        request.state.request_id,
    ) as connection:
        row = await connection.fetchrow(
            """
            select
                o.id as owner_id,
                o.display_name,
                o.username,
                o.owner_type,
                o.commission_bps,
                o.created_at,
                m.created_at as membership_created_at
            from tcg.owners o
            join tcg.owner_memberships m
              on m.owner_id=o.id
             and m.user_id=tcg.current_user_id()
             and m.active
             and (m.role='OWNER' or (m.role='PLATFORM_ADMIN' and tcg.is_platform_admin()))
            where o.id=$1
              and o.active
            """,
            owner_id,
        )
    if row is None:
        raise HTTPException(status_code=403, detail="Owner profile unavailable")
    return jsonable_encoder(
        {
            "profile": dict(row),
            "email": user.email,
        }
    )


@router.patch("/profile")
async def update_owner_profile(
    payload: OwnerProfileUpdate,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    access: Annotated[dict, Depends(require_owner_portal_request)],
) -> dict:
    del access  # Database function independently enforces the current membership.
    try:
        async with user_connection(
            request.app.state.db_pool,
            user.user_id,
            request.state.request_id,
        ) as connection:
            row = await connection.fetchrow(
                "select * from tcg.update_owner_profile($1,$2)",
                payload.display_name,
                payload.username,
            )
    except asyncpg.UniqueViolationError as exc:
        raise HTTPException(status_code=409, detail="That username is already taken") from exc
    except asyncpg.InvalidParameterValueError as exc:
        raise HTTPException(status_code=422, detail="Invalid profile details") from exc

    if row is None:
        raise HTTPException(status_code=500, detail="Owner profile could not be updated")
    return jsonable_encoder(
        {
            "profile": dict(row),
            "email": user.email,
        }
    )


@router.get("/overview")
async def owner_overview(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    access: Annotated[dict, Depends(require_owner_portal_request)],
) -> dict:
    owner_id = access["owner_id"]
    async with user_connection(
        request.app.state.db_pool,
        user.user_id,
        request.state.request_id,
    ) as connection:
        summary = await connection.fetchrow(
            """
            select
                count(*) filter(where status in ('DRAFT','INSPECTION','APPROVED','RESERVED'))::int as total_inventory_count,
                count(*) filter(where status in ('DRAFT','INSPECTION','APPROVED','RESERVED') and p.product_type='CARD')::int as total_card_count,
                count(*) filter(where status in ('DRAFT','INSPECTION','APPROVED','RESERVED') and p.product_type in ('SEALED','COLLECTION'))::int as total_sealed_count,
                count(*) filter(where status in ('DRAFT','INSPECTION','APPROVED','RESERVED')
                    and market_value_minor is not null and exists(select 1 from tcg.pricing_snapshots ps
                    where ps.id=i.latest_pricing_snapshot_id and ps.owner_id=i.owner_id and ps.inventory_id=i.id
                    and ps.evidence->>'method'='CARDMARKET_GUIDE_V1'))::int as guide_estimate_count,
                count(*) filter (where status='DRAFT')::int as draft_count,
                count(*) filter (where status='INSPECTION')::int as inspection_count,
                count(*) filter (where status='APPROVED')::int as approved_count,
                count(*) filter (where status='RESERVED')::int as reserved_count,
                count(*) filter (where status='SOLD')::int as sold_count,
                count(*) filter (where status='WITHDRAWN')::int as withdrawn_count,
                count(*) filter (
                    where status in ('DRAFT','INSPECTION','APPROVED','RESERVED')
                    and market_value_minor is not null
                )::int as active_valued_count,
                count(*) filter (
                    where status in ('DRAFT','INSPECTION','APPROVED','RESERVED')
                    and market_value_minor is null
                )::int as active_unvalued_count,
                coalesce(sum(market_value_minor) filter (
                    where status in ('DRAFT','INSPECTION','APPROVED','RESERVED')
                ),0)::bigint as active_market_value_minor,
                coalesce(sum(store_price_minor) filter (
                    where status in ('DRAFT','INSPECTION','APPROVED','RESERVED')
                ),0)::bigint as active_store_price_minor,
                coalesce(sum(coalesce(store_price_minor,recommended_retail_minor)) filter (
                    where status in ('DRAFT','INSPECTION','APPROVED','RESERVED')
                ),0)::bigint as active_store_value_minor
            from tcg.inventory_items i
            join tcg.catalogue_products p on p.id=i.catalogue_id
            where owner_id=$1
            """,
            owner_id,
        )

        shared = await shared_owner_portfolio(connection, owner_id, user.user_id)
        refs = reference_totals(shared)
        summary = dict(summary)
        summary["collection_states"] = await collection_state_counts(connection, owner_id)
        summary.update(recommended_totals(shared))
        summary.update(active_market_value_minor=refs["total_minor"], active_valued_count=refs["valued_count"],
                       active_unvalued_count=refs["unvalued_count"], guide_estimate_count=refs["estimate_count"],
                       guide_estimate_value_minor=refs["estimate_total_minor"],
                       out_of_date_count=refs["out_of_date_count"],
                       out_of_date_last_known_minor=refs["out_of_date_last_known_minor"],
                       valuation_basis="SHARED_CATALOGUE_V1")

    return jsonable_encoder(
        {
            "owner": {
                "display_name": access["display_name"],
                "owner_type": access["owner_type"],
            },
            "summary": summary,
        }
    )


@router.get("/insights")
async def owner_insights(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    access: Annotated[dict, Depends(require_owner_portal_request)],
) -> dict:
    """Owner-scoped portfolio insights using persisted pricing snapshots only."""

    owner_id = access["owner_id"]
    async with user_connection(
        request.app.state.db_pool,
        user.user_id,
        request.state.request_id,
    ) as connection:
        shared = await shared_owner_portfolio(connection, owner_id, user.user_id)
        top_valued = sorted((item for item in shared if item["market_value_minor"] is not None),
                            key=lambda item: (-item["market_value_minor"], str(item["id"])))[:6]
        for item in top_valued:
            item["inventory_id"] = item["id"]
            item["store_value_minor"] = item.get("store_price_minor") or item.get("recommended_retail_minor")
        await add_reference_artwork(connection, top_valued)
        await add_shared_inventory_media(connection, top_valued)
        movement = await shared_weekly_movers(connection, shared)
        movers = movement["movers"][:6]
        await add_reference_artwork(connection, movers)
        await add_shared_inventory_media(connection, movers)

    return jsonable_encoder(
        {
            "top_valued": [dict(row) for row in top_valued],
            "weekly_movers": [dict(row) for row in movers],
            "weekly_window_days": 7,
            "weekly_movers_summary": movement["summary"],
        }
    )


def _whatnot_sales_channel_set(settings) -> bool:
    """True when Whatnot's Shopify sales channel is configured (a malformed value counts as not set)."""
    try:
        return bool(whatnot_publication_id(settings))
    except Exception:  # noqa: BLE001 - the channel list must never fail on this
        return False


@router.get("/channels")
async def owner_channels(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    access: Annotated[dict, Depends(require_owner_portal_request)],
    search: str | None = Query(default=None, max_length=160),
    channel: str | None = Query(default=None, max_length=20),
    limit: int = Query(default=60, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> dict:
    """Owner-scoped sales-channel state. Postgres remains the inventory source of truth."""

    owner_id = access["owner_id"]
    query = (search or "").strip()
    selected_channel = (channel or "ALL").strip().upper()
    if selected_channel not in {"ALL", "SHOPIFY", "EBAY"}:
        raise HTTPException(status_code=422, detail="Unsupported channel filter")

    params: list[object] = [owner_id]
    filters = ["i.owner_id=$1"]
    if query:
        params.append(f"%{query}%")
        idx = len(params)
        filters.append(
            f"""(
                i.inventory_code ilike ${idx}
                or p.name ilike ${idx}
                or p.set_name ilike ${idx}
                or coalesce(p.card_number,'') ilike ${idx}
                or p.game ilike ${idx}/*english*/
            )"""
        )
    if selected_channel == "SHOPIFY":
        filters.append("shopify.sync_state is not null")
    elif selected_channel == "EBAY":
        filters.append("ebay.state is not null")
    where = " and ".join(filters)

    settings = get_settings()
    async with user_connection(
        request.app.state.db_pool,
        user.user_id,
        request.state.request_id,
    ) as connection:
        # English names find Japanese cards too (19 Dec 2026; english_display, switch off by default).
        english_ids = (await english_display.catalogue_search_ids(connection, query))[0] if query else []
        if english_ids:
            params.append(english_ids)
        where = where.replace("/*english*/", f" or p.id=any(${len(params)}::uuid[])" if english_ids else "")
        shopify_counts = await connection.fetch(
            """
            with latest as (
                select distinct on (inventory_id) inventory_id,owner_id,sync_state
                from tcg.shopify_inventory_links
                where owner_id=$1 and not test_mode
                order by inventory_id,linked_at desc,id desc
            )
            select case when l.sync_state='PUBLISHED'
                          and i.sale_intent='PERSONAL_COLLECTION'
                        then 'REVIEW_REQUIRED' else l.sync_state end as state,
                   count(*)::int as count
            from latest l join tcg.inventory_items i
              on i.id=l.inventory_id and i.owner_id=l.owner_id
            group by 1 order by 1
            """,
            owner_id,
        )
        ebay_counts = await connection.fetch(
            """
            with latest as (
                select distinct on (inventory_id) inventory_id,owner_id,state
                from tcg.ebay_inventory_links
                where owner_id=$1
                order by inventory_id,created_at desc,id desc
            )
            select case when l.state='LIVE'
                          and i.sale_intent='PERSONAL_COLLECTION'
                        then 'REVIEW_REQUIRED' else l.state end as state,
                   count(*)::int as count
            from latest l join tcg.inventory_items i
              on i.id=l.inventory_id and i.owner_id=l.owner_id
            group by 1 order by 1
            """,
            owner_id,
        )
        ebay_connection = await connection.fetchrow(
            """
            select status,marketplace_id,connected_at,last_verified_at,last_error_code
            from tcg.ebay_seller_connections
            where owner_id=$1
            order by connected_at desc,id desc
            limit 1
            """,
            UUID(settings.ebay_shared_store_owner_id) if settings.ebay_shared_store_owner_id else owner_id,
        )
        total = await connection.fetchval(
            f"""
            select count(*)::int
            from tcg.inventory_items i
            join tcg.catalogue_products p on p.id=i.catalogue_id
            left join lateral (
                select l.sync_state
                from tcg.shopify_inventory_links l
                where l.owner_id=$1 and l.inventory_id=i.id
                order by l.linked_at desc,l.id desc
                limit 1
            ) shopify on true
            left join lateral (
                select l.state
                from tcg.ebay_inventory_links l
                where l.owner_id=$1 and l.inventory_id=i.id
                order by l.created_at desc,l.id desc
                limit 1
            ) ebay on true
            where {where}
            """,
            *params,
        )
        page_params = [*params, limit, offset]
        rows = await connection.fetch(
            f"""
            select
                i.id, i.id as inventory_id, i.catalogue_id,
                i.condition, i.grading_company, i.grade, i.seal_status,
                i.store_price_minor, p.product_type, p.language as catalogue_language,
                i.inventory_code,
                i.status as inventory_status,i.sale_intent,i.version,
                p.game,p.name,p.set_name,p.card_number,p.variant,p.rarity,
                coalesce(i.language,p.language) as language,
                shopify.sync_state as shopify_state,
                shopify.synced_price_minor as shopify_price_minor,
                shopify.last_synced_at as shopify_last_synced_at,
                shopify.test_mode as shopify_test_mode,
                ebay.state as ebay_state,
                ebay.listed_price_minor as ebay_price_minor,
                ebay.last_verified_at as ebay_last_verified_at,
                ebay.last_error_code as ebay_last_error_code,
                ebay.listing_id as ebay_listing_id
            from tcg.inventory_items i
            join tcg.catalogue_products p on p.id=i.catalogue_id
            left join lateral (
                select
                    l.sync_state,l.synced_price_minor,l.last_synced_at,l.test_mode
                from tcg.shopify_inventory_links l
                where l.owner_id=$1 and l.inventory_id=i.id
                order by l.linked_at desc,l.id desc
                limit 1
            ) shopify on true
            left join lateral (
                select
                    l.state,l.listed_price_minor,l.last_verified_at,
                    l.last_error_code,l.listing_id
                from tcg.ebay_inventory_links l
                where l.owner_id=$1 and l.inventory_id=i.id
                order by l.created_at desc,l.id desc
                limit 1
            ) ebay on true
            where {where}
            order by greatest(
                coalesce(shopify.last_synced_at,'epoch'::timestamptz),
                coalesce(ebay.last_verified_at,'epoch'::timestamptz)
            ) desc,
            i.inventory_code
            limit ${len(page_params)-1} offset ${len(page_params)}
            """,
            *page_params,
        )

        items = [dict(row) for row in rows]
        await add_reference_artwork(connection, items)
        await add_shared_inventory_media(connection, items)
        await add_shared_reference_values(connection, items)
        for item in items:
            # Actual remote asking prices remain in the channel-specific fields.
            item["store_value_minor"] = item.get("store_price_minor")
            item["channel_sync_blockers"] = {"EBAY": ebay_listing_scope_blocker(access["owner_type"], item["product_type"])}

    shopify_configured = bool(
        settings.shopify_shop_domain
        and settings.shopify_client_id
        and settings.shopify_client_secret
    )
    ebay_data = dict(ebay_connection) if ebay_connection is not None else None
    return jsonable_encoder(
        {
            "channels": [
                {
                    "code": "SHOPIFY",
                    "label": "Drop Rate Shopify",
                    "sync_enabled": settings.shopify_seller_sync_enabled and settings.shopify_publish_enabled,
                    "available": True,
                    "connected": shopify_configured,
                    "connection_status": (
                        "PLATFORM_MANAGED" if shopify_configured else "NOT_CONFIGURED"
                    ),
                    "states": [dict(row) for row in shopify_counts],
                },
                {
                    "code": "EBAY",
                    "label": "Drop Rate eBay",
                    "sync_enabled": bool(settings.ebay_seller_sync_enabled and settings.ebay_publish_enabled and settings.ebay_shared_store_owner_id
                                         and not ebay_listing_scope_blocker(access["owner_type"], "CARD")),
                    "sync_unavailable_reason": ebay_listing_scope_blocker(access["owner_type"], "CARD"),
                    "available": True,
                    "connected": bool(
                        ebay_data
                        and ebay_data.get("status") in {"CONNECTED", "READY"}
                    ),
                    "connection_status": (
                        ebay_data.get("status") if ebay_data else "NOT_CONNECTED"
                    ),
                    "marketplace_id": (
                        ebay_data.get("marketplace_id") if ebay_data else None
                    ),
                    "last_verified_at": (
                        ebay_data.get("last_verified_at") if ebay_data else None
                    ),
                    "last_error_code": (
                        ebay_data.get("last_error_code") if ebay_data else None
                    ),
                    "states": [dict(row) for row in ebay_counts],
                },
                {
                    "code": "WHATNOT",
                    "label": "Whatnot",
                    # Drop Rate's own Whatnot account, set up by the founder in
                    # Railway. connection_status is NOT_CONNECTED, PUBLISHING_OFF
                    # or CONNECTED; "connected" and "sync_enabled" follow it.
                    # Only yes/no facts leave the server, never a credential.
                    **whatnot_channel_status(settings),
                    "available": whatnot_channel_status(settings)["connected"],
                    "connection_mode": "PLATFORM_MANAGED",
                    # How a card actually reaches Whatnot today: the Shopify product is
                    # added to Whatnot's Shopify sales channel, where it arrives as a
                    # listing to activate. Selling never uses the direct Whatnot API.
                    "via_shopify_sales_channel": _whatnot_sales_channel_set(settings),
                    "states": [],
                },
            ],
            "total": int(total or 0),
            "limit": limit,
            "offset": offset,
            "items": items,
            "source_of_truth": "DROP_RATE",
        }
    )


def search_printing_key(language: object, card_number: object, printing_id: object) -> tuple[str, str, str]:
    """One printing in card search: language, card number (letters and digits only) and printing id.

    A catalogue row made from a library printing keeps that printing id as its variant (OP12-118_p1),
    so the two compare equal; so does one printing offered by two library providers.
    """
    number = "".join(character for character in str(card_number or "").upper() if character.isalnum())
    return (str(language or "").strip().casefold(), number, str(printing_id or "").strip().casefold())


@router.get("/catalogue-search")
async def owner_catalogue_search(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    access: Annotated[dict, Depends(require_owner_portal_request)],
    q: str = Query(min_length=2, max_length=80),
    limit: int = Query(default=12, ge=1, le=30),
    include_reference: bool = Query(default=False),
    run_id: UUID | None = Query(default=None),
) -> dict:
    """Search canonical cards and, for scan correction, the governed reference library."""

    query = q.strip()
    if len(query) < 2:
        raise HTTPException(status_code=422, detail="Search needs at least 2 characters")
    normalised = "".join(character for character in query.upper() if character.isalnum())
    reference_number_key = collector_key(query)
    owner_id = access["owner_id"]

    async with user_connection(
        request.app.state.db_pool,
        user.user_id,
        request.state.request_id,
    ) as connection:
        # English names find Japanese cards too (19 Dec 2026; english_display, switch off by default).
        english_ids, english_exact = await english_display.catalogue_search_ids(connection, query)
        english_reference = (" or " + english_display.reference_match_sql("c", "'%'||$1||'%'")
                             if include_reference and await english_display.tables_ready(connection) else "")
        rows = await connection.fetch(
            """
            select
                p.id,p.game,p.name,p.set_name,p.card_number,p.variant,p.rarity,p.language,
                pr.system_code,
                value.market_value_minor,
                value.recommended_retail_minor,
                value.pricing_updated_at,
                value.basis_condition,
                value.basis_language,
                value.valuation_source as market_value_source,
                (
                    select coalesce(m.shopify_cdn_url,m.public_source_url)
                    from tcg.media_assets m
                    where m.catalogue_id=p.id
                      and m.scope='CANONICAL_CARD'
                      and m.side='FRONT'
                      and m.media_kind='IMAGE'
                      and m.approval_status='APPROVED'
                      and m.rights_status='VERIFIED'
                      and (
                        (m.scope='INVENTORY_ITEM' and m.rights_tier='FIRST_PARTY_CAPTURE')
                        or (
                          m.scope in ('CANONICAL_CARD','CANONICAL_PRODUCT')
                          and m.rights_tier='STOREFRONT_ALLOWED'
                        )
                      )
                      and m.source_status='ACTIVE'
                      and m.revoked_at is null
                      and coalesce(m.shopify_cdn_url,m.public_source_url) is not null
                    order by m.approved_at desc nulls last,m.created_at desc,m.id
                    limit 1
                ) as image_url
            from tcg.catalogue_products p
            join tcg.catalogue_product_profiles pr on pr.catalogue_id=p.id
            left join lateral tcg.catalogue_reference_value_v2(
                p.id,
                nullif(p.language,'')
            ) value on true
            where p.product_type='CARD'
              and (
                p.card_number ilike '%'||$1||'%'
                or p.name ilike '%'||$1||'%'
                or p.set_name ilike '%'||$1||'%'
                or upper(regexp_replace(coalesce(p.card_number,''),'[^A-Za-z0-9]','','g'))
                   = $2
                or p.id = any($4::uuid[])
              )
            order by
              case
                when $2 <> '' and upper(regexp_replace(coalesce(p.card_number,''),'[^A-Za-z0-9]','','g'))=$2 then 0
                when lower(coalesce(p.card_number,''))=lower($1) then 1
                when lower(coalesce(p.name,''))=lower($1) or p.id = any($5::uuid[]) then 2
                when p.card_number ilike $1||'%' then 3
                else 4
              end,
              p.game,p.set_name,p.card_number,p.name,p.id
            limit $3
            """,
            query,
            normalised,
            limit,
            english_ids,
            english_exact,
        )
        canonical_items = [
            {**dict(row), "source_kind": "CATALOGUE", "requires_materialization": False}
            for row in rows
        ]
        items = list(canonical_items)

        if include_reference:
            reference_budget = min(max(5, limit // 2), limit)
            canonical_budget = max(0, limit - reference_budget)
            items = canonical_items[:canonical_budget]
            if run_id is None:
                raise HTTPException(
                    status_code=422,
                    detail="Recognition run is required for reference-library search",
                )
            run = await connection.fetchrow(
                """
                select id,status,system_code,ai_observation
                from tcg.recognition_runs
                where id=$1 and owner_id=$2
                """,
                run_id,
                owner_id,
            )
            if run is None:
                raise HTTPException(status_code=404, detail="Recognition run not found")
            if run["status"] not in ('EXACT_CANDIDATE','NEEDS_REVIEW','NO_MATCH','FAILED'):
                raise HTTPException(
                    status_code=409,
                    detail="Recognition run is not ready for correction search",
                )

            observation = run["ai_observation"] or {}
            preferred_language = str(observation.get("language") or "")
            reference_rows = await connection.fetch(
                """
                with matching_cards as materialized (
                    select c.*
                    from tcg.reference_cards c
                    where
                      ($2<>'' and c.number_key=$2)
                      or (
                        c.system_code=$3
                        and (
                          c.card_number ilike '%'||$1||'%'
                          or c.name ilike '%'||$1||'%'/*english*/
                        )
                      )
                    limit $5
                )
                select
                    c.provider,c.system_code,c.language,c.provider_id,c.name,
                    s.name as set_name,c.card_number,
                    c.provider_id as variant,c.rarity,c.finish,c.image_url,
                    mapped.catalogue_id as mapped_catalogue_id,
                    coalesce(exact_snapshot.market_value_minor,ref_market.market_value_minor,
                             ref_catalogue.market_value_minor) as reference_market_value_minor,
                    coalesce(exact_snapshot.pricing_updated_at,ref_market.pricing_updated_at,
                             ref_catalogue.pricing_updated_at) as reference_pricing_updated_at,
                    case when exact_snapshot.market_value_minor>0 then exact_snapshot.valuation_source
                         when ref_market.market_value_minor>0 then ref_market.quotes->0->>'source'
                         when ref_catalogue.market_value_minor>0 then 'CARDMARKET_CATALOGUE'
                         else null end as reference_value_source
                from matching_cards c
                join tcg.reference_sets s
                  using(provider,system_code,language,set_id)
                left join lateral (
                    select m.catalogue_id
                    from tcg.provider_catalogue_mappings m
                    where m.source_provider=c.provider
                      and m.provider_entity_type='CARD_PRINTING'
                      and m.provider_id=c.provider_id
                      and m.provider_variant_key=''
                      and m.provider_language=c.language
                      and m.system_code=c.system_code
                      and m.match_status='VERIFIED'
                    limit 1
                ) mapped on true
                -- Owner-independent reference evidence. Ambiguous mappings are
                -- never treated as approval to inherit somebody else's price.
                left join lateral tcg.catalogue_reference_value_v2(
                    mapped.catalogue_id, nullif(c.language,'')
                ) exact_snapshot on mapped.catalogue_id is not null
                left join tcg.reference_market_prices ref_market
                  on (ref_market.provider,ref_market.system_code,ref_market.language,ref_market.provider_id)=
                     (c.provider,c.system_code,c.language,c.provider_id)
                 and ref_market.market_value_minor>0
                 and (coalesce(ref_market.quotes->0->>'match_basis','')<>'CARDTRADER_MASTERS_NUMBER_RARITY_SINGLETON_CARDMARKET_ID'
                      or c.rarity is not distinct from ref_market.quotes->0->>'reference_rarity')
                 and ref_market.pricing_updated_at between now()-interval '7 days' and now()
                 and (
                    (ref_market.quotes->0->>'source' in ('TCGDEX_CARDMARKET','TCGDEX_CARDMARKET_VARIANT')
                      and ref_market.quotes->0->>'reference_language'=c.language)
                    or (ref_market.quotes->0->>'source'='CARDMARKET_BULK_SINGLES'
                      and ref_market.quotes->0->'reference_identity'=jsonb_build_object(
                          'name',c.name,'set_id',c.set_id,'card_number',c.card_number,'set_name',s.name))
                 )
                left join tcg.reference_catalogue_prices ref_catalogue
                  on (ref_catalogue.provider,ref_catalogue.system_code,ref_catalogue.language,ref_catalogue.provider_id)=
                     (c.provider,c.system_code,c.language,c.provider_id)
                 and ref_catalogue.market_value_minor>0
                 and ref_catalogue.pricing_updated_at between now()-interval '7 days' and now()
                 and ref_catalogue.quotes->0->>'source'='CARDMARKET_CATALOGUE'
                 and ref_catalogue.quotes->0->'reference_identity'=jsonb_build_object(
                     'name',c.name,'set_id',c.set_id,'card_number',c.card_number,'set_name',s.name)
                where (s.release_date is null or s.release_date<=current_date)
                order by
                  case
                    when $2<>'' and c.number_key=$2 then 0
                    when lower(coalesce(c.card_number,''))=lower($1) then 1
                    when lower(coalesce(c.name,''))=lower($1)/*english_exact*/ then 2
                    when c.card_number ilike $1||'%' then 3
                    else 4
                  end,
                  case when c.system_code=$3 then 0 else 1 end,
                  case when c.language=$4 then 0 when c.language='Unknown' then 1 else 2 end,
                  c.provider,c.system_code,c.language,c.provider_id
                limit $5
                """.replace("/*english*/", english_reference).replace(
                    "/*english_exact*/", english_reference and " or " + english_display.reference_match_sql("c", "$1")),
                query,
                reference_number_key,
                str(run["system_code"] or ""),
                preferred_language,
                max(limit * 3, 30),
            )
            seen_catalogue_ids = {
                str(item["id"]) for item in canonical_items if item.get("id")
            }
            seen_reference_keys: set[tuple[str, str, str, str]] = set()
            # 6 Dec 2026: a card searched by number showed the same printing up to three times
            # (a catalogue row made from a library printing but never linked to it, and the same
            # printing from two providers), each with the same picture. Only one row per printing.
            shown_printings = {
                search_printing_key(item.get("language"), item.get("card_number"), item.get("variant"))
                for item in items if item.get("variant")
            }
            for row in reference_rows:
                mapped_id = row["mapped_catalogue_id"]
                if mapped_id is not None and str(mapped_id) in seen_catalogue_ids:
                    continue
                reference_key = (
                    str(row["provider"]),
                    str(row["system_code"]),
                    str(row["language"]),
                    str(row["provider_id"]),
                )
                if reference_key in seen_reference_keys:
                    continue
                seen_reference_keys.add(reference_key)
                printing = search_printing_key(row["language"], row["card_number"], row["provider_id"])
                if printing in shown_printings:
                    continue
                shown_printings.add(printing)
                item = dict(row)
                item["id"] = mapped_id
                item["game"] = GAME_BY_SYSTEM.get(item["system_code"], item["system_code"])
                item["market_value_minor"] = item.pop("reference_market_value_minor", None)
                item["recommended_retail_minor"] = None
                item["pricing_updated_at"] = item.pop("reference_pricing_updated_at", None)
                item["market_value_source"] = item.pop("reference_value_source", None)
                item["pricing_status"] = (
                    "NO_VERIFIED_VALUATION" if item["market_value_minor"] is None
                    else "REFERENCE_ESTIMATE" if item["market_value_source"] in {
                        "CARDMARKET_ESTIMATE", "CARDMARKET_BULK_SINGLES",
                        "TCGDEX_CARDMARKET", "TCGDEX_CARDMARKET_VARIANT", "CARDMARKET_CATALOGUE"
                    } else "AVAILABLE"
                )
                item["basis_condition"] = None
                item["basis_language"] = item["language"]
                item["source_kind"] = "REFERENCE"
                item["requires_materialization"] = mapped_id is None
                items.append(item)
                if mapped_id is not None:
                    seen_catalogue_ids.add(str(mapped_id))
                if len(items) >= limit:
                    break

            if len(items) < limit:
                selected_catalogue_ids = {
                    str(item["id"]) for item in items if item.get("id")
                }
                for item in canonical_items[canonical_budget:]:
                    if item.get("id") and str(item["id"]) in selected_catalogue_ids:
                        continue
                    if item.get("variant") and search_printing_key(
                            item.get("language"), item.get("card_number"), item.get("variant")) in shown_printings:
                        continue
                    items.append(item)
                    if item.get("id"):
                        selected_catalogue_ids.add(str(item["id"]))
                    if len(items) >= limit:
                        break

        # English words for Japanese cards in the scanner and search results (19 Dec 2026; switch off).
        items = [*await english_display.overlay(connection, items[:limit], catalogue_field="id"), *items[limit:]]

    return jsonable_encoder({"items": items[:limit], "query": query})


@router.get("/inventory/photo-actions")
async def owner_inventory_photo_actions(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    access: Annotated[dict, Depends(require_owner_portal_request)],
    limit: int = Query(default=50,ge=1,le=100),
    offset: int = Query(default=0,ge=0),
) -> dict:
    """Private owner Action Required queue; never proof of image-byte delivery."""
    async with user_connection(
        request.app.state.db_pool,
        user.user_id,
        request.state.request_id,
        readonly_snapshot=True,
    ) as connection:
        return await photo_action_queue(
            connection,access["owner_id"],limit=limit,offset=offset)


@router.get("/inventory")
async def owner_inventory(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    access: Annotated[dict, Depends(require_owner_portal_request)],
    search: str | None = Query(default=None, max_length=160),
    status: str | None = Query(default=None, max_length=30),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    group_copies: bool = False,
    category: CollectionCategory = "",
    game: str = Query(default="", max_length=80),
    language: str = Query(default="", max_length=80),
    grading: CollectionGrading = "",
    format: CollectionFormat = "",
    listing_state: ListingState = "",
    prepare_selling: bool = False,
    sort: CollectionSort = "updated",
    include_facets: bool = False,
) -> dict:
    owner_id = access["owner_id"]
    search_value = (search or "").strip()
    status_value = (status or "").strip().upper()

    params: list[object] = [owner_id]
    filters = ["i.owner_id=$1"]

    if search_value:
        params.append(f"%{search_value}%")
        idx = len(params)
        filters.append(
            f"""(
                i.inventory_code ilike ${idx}
                or p.name ilike ${idx}
                or p.set_name ilike ${idx}
                or coalesce(p.card_number,'') ilike ${idx}
                or p.game ilike ${idx}/*english*/
            )"""
        )

    if status_value:
        if status_value not in VISIBLE_STATUSES:
            filters.append("false")
        else:
            params.append(status_value)
            filters.append(f"i.status=${len(params)}")
    else:
        # Collection is the stock still held by this owner. Removed and sold
        # records remain available to explicit history reads and transactions.
        # Apply this before counts, copy grouping, value sorting and pagination.
        filters.append(ACTIVE_COLLECTION_SQL)

    append_collection_filters(filters, params, category=category, game=game,
        language=language, grading=grading, format=format, listing_state=listing_state,
        prepare_selling=prepare_selling)
    where = " and ".join(filters)

    async with user_connection(
        request.app.state.db_pool,
        user.user_id,
        request.state.request_id,
        readonly_snapshot=sort in {"value_desc", "value_asc"},
    ) as connection:
        # English names find Japanese cards in the collection too (19 Dec 2026; switch off by default).
        english_ids = (await english_display.catalogue_search_ids(connection, search_value))[0] if search_value else []
        if english_ids:
            params.append(english_ids)
        where = where.replace("/*english*/", f" or p.id=any(${len(params)}::uuid[])" if english_ids else "")
        copy_total = None
        facets = await collection_facets(connection, owner_id) if include_facets else None
        value_page = None
        if sort in {"value_desc", "value_asc"}:
            value_page = await inventory_value_page(connection, where, params, limit, offset,
                grouped=group_copies, descending=sort == "value_desc")
            total, copy_total, group_ids = value_page.total, value_page.copy_total, value_page.ids
            params.append(group_ids)
            where += f" and i.id=any(${len(params)}::uuid[])"
        elif group_copies:
            total, copy_total, group_ids = await inventory_group_page(
                connection, where, params, limit, offset, sort=sort
            )
            params.append(group_ids)
            where += f" and i.id=any(${len(params)}::uuid[])"
        else:
            total = await connection.fetchval(
                f"""
                select count(*)::int
                from tcg.inventory_items i
                join tcg.catalogue_products p on p.id=i.catalogue_id
                left join tcg.sealed_product_details sd on sd.catalogue_id=p.id
                left join lateral (
                    select a.value_code
                    from tcg.catalogue_taxonomy_assignments a
                    where a.catalogue_id=p.id
                      and a.scope_kind='SEALED'
                      and a.dimension_code='SEALED_TYPE'
                    order by
                      case when a.verification_status='VERIFIED' then 0 else 1 end,
                      a.created_at desc
                    limit 1
                ) sealed_type on true
                where {where}
                """,
                *params,
            )

        pagination = "" if group_copies or value_page is not None else f"limit ${len(params)+1} offset ${len(params)+2}"
        page_params = params if group_copies or value_page is not None else [*params, limit, offset]
        rows = await connection.fetch(
            f"""
            select
                i.inventory_code,
                i.id,i.catalogue_id,i.version,i.sale_intent,
                case when {PUBLISHED_SQL} then 'PUBLISHED' end as shopify_state,
                (nullif(btrim(i.certificate_number),'') is not null) as has_certificate,
                p.product_type,
                p.game,
                {BRAND_SQL} as brand,
                case
                  when p.product_type in ('SEALED','COLLECTION')
                  then coalesce(nullif(sd.attributes->>'display_name_en',''),p.name)
                  else p.name
                end as name,
                case
                  when p.product_type in ('SEALED','COLLECTION')
                  then coalesce(nullif(sd.attributes->>'set_name_en',''),p.set_name)
                  else p.set_name
                end as set_name,
                p.card_number,
                p.variant,
                p.rarity,
                coalesce(i.language,p.language) as language,
                p.language as catalogue_language,
                i.condition,
                i.seal_status,
                sealed_type.value_code as sealed_product_type,
                i.grading_company,
                i.grade,
                i.status,
                i.market_value_minor,
                (select ps.evidence->>'method' from tcg.pricing_snapshots ps
                 where ps.id=i.latest_pricing_snapshot_id and ps.owner_id=i.owner_id
                   and ps.inventory_id=i.id and ps.catalogue_id=i.catalogue_id) as pricing_method,
                i.store_price_minor,
                i.recommended_retail_minor,
                i.pricing_updated_at,
                i.created_at,
                i.updated_at,
                (
                  p.product_type in ('SEALED','COLLECTION')
                  and coalesce((i.source_record->>'canonical_identity_verified')::boolean,false)
                  and i.market_value_minor is null
                ) as can_refresh_market,
                (
                    select coalesce(m.shopify_cdn_url,m.public_source_url)
                    from tcg.media_assets m
                    where (
                        (m.scope='INVENTORY_ITEM' and m.inventory_id=i.id)
                        or (
                            m.scope in ('CANONICAL_CARD','CANONICAL_PRODUCT')
                            and m.inventory_id is null
                            and m.catalogue_id=i.catalogue_id
                        )
                    )
                      and m.approval_status='APPROVED'
                      and m.rights_status='VERIFIED'
                      and (
                        (m.scope='INVENTORY_ITEM' and m.rights_tier='FIRST_PARTY_CAPTURE')
                        or (
                          m.scope in ('CANONICAL_CARD','CANONICAL_PRODUCT')
                          and m.rights_tier='STOREFRONT_ALLOWED'
                        )
                      )
                      and m.source_status='ACTIVE'
                      and m.revoked_at is null
                      and coalesce(m.shopify_cdn_url,m.public_source_url) is not null
                    order by
                      (m.inventory_id=i.id) desc,
                      (m.side='FRONT') desc,
                      m.approved_at desc nulls last,
                      m.created_at desc
                    limit 1
                ) as image_url
            from tcg.inventory_items i
            join tcg.catalogue_products p on p.id=i.catalogue_id
            left join tcg.sealed_product_details sd on sd.catalogue_id=p.id
            left join lateral (
                select a.value_code
                from tcg.catalogue_taxonomy_assignments a
                where a.catalogue_id=p.id
                  and a.scope_kind='SEALED'
                  and a.dimension_code='SEALED_TYPE'
                order by
                  case when a.verification_status='VERIFIED' then 0 else 1 end,
                  a.created_at desc
                limit 1
            ) sealed_type on true
            where {where}
            order by {collection_order_sql(sort)}
            {pagination}
            """,
            *page_params,
        )

        items = [dict(row) for row in rows]
        if value_page is not None:
            value_page.apply(items)
        else:
            await add_shared_reference_values(connection, items)
        # Display only: a Drop Rate estimate where the row's reference value shows nothing
        # (TCG_DROP_RATE_ESTIMATES_DISPLAY_ENABLED). Never in totals, valuation or sell prefill.
        await add_to_inventory_items(connection, items)
        # Football copies: their printing's figure, display only (TCG_FOOTBALL_PRICES_DISPLAY_ENABLED).
        from .football_prices import add_to_held_items
        await add_to_held_items(connection, items)
        # "Worth grading" marker for raw cards: a small summary per row; the
        # item page carries the full evidence. Read-only, off unless enabled.
        await add_grading_checks(connection, items, getattr(request.app.state, "settings", None))
        for item in items:
            if item.get("grading_check"):
                item["grading_check"] = grading_summary(item["grading_check"])
        await add_reference_artwork(connection, items)
        await add_shared_inventory_media(connection, items)
        # 21 Dec 2026 (slab_display.py, switch default off): slabs with no real photo are drawn as slabs.
        from .slab_display import add_slab_illustrations
        await add_slab_illustrations(connection, items)
        # English words for Japanese cards (19 Dec 2026; english_display.py): display text only.
        items = await english_display.overlay(connection, items)

        # Preserve the selected group order after fetching all exact copies.
        # Otherwise a name-sorted page would be silently reordered by updates.
        if group_copies or value_page is not None:
            positions = {str(identifier): position for position, identifier in enumerate(group_ids)}
            items.sort(key=lambda item: positions.get(str(item["id"]), len(positions)))

    return jsonable_encoder(
        {
            "owner": {
                "display_name": access["display_name"],
                "owner_type": access["owner_type"],
            },
            "total": int(total or 0),
            "limit": limit,
            "offset": offset,
            "items": items,
            "grouped": group_copies,
            "copy_total": copy_total if group_copies else int(total or 0),
            "facets": facets,
            "sort": sort,
        }
    )




@router.post("/inventory/{inventory_code}/refresh-market")
async def owner_refresh_inventory_market(
    inventory_code: str,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    access: Annotated[dict, Depends(require_owner_portal_request)],
) -> dict:
    code = inventory_code.strip().upper()
    if not code.startswith("INV-") or len(code) > 80:
        raise HTTPException(status_code=422, detail="Invalid inventory code")

    result = await refresh_verified_sealed_ebay_market(
        request.app.state.db_pool,
        user_id=user.user_id,
        request_id=request.state.request_id,
        owner_id=UUID(str(access["owner_id"])),
        inventory_code=code,
    )
    if result.get("status") == "BLOCKED":
        raise HTTPException(
            status_code=422,
            detail=str(result.get("detail") or "Insufficient exact UK sold evidence"),
        )
    return jsonable_encoder(result)


@router.post("/graded-certificate-intake", status_code=201)
async def owner_graded_certificate_intake(
    payload: OwnerGradedCertificateIntakeRequest,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    access: Annotated[dict, Depends(require_owner_portal_request)],
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=96)],
    background_tasks: BackgroundTasks = None,
) -> dict:
    """Create seller-owned DRAFT inventory from a human-confirmed slab/certificate flow."""

    try:
        request_key = UUID(idempotency_key.strip())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Idempotency-Key must be a UUID") from exc

    owner_id = UUID(str(access["owner_id"]))
    payload_hash = _owner_graded_payload_hash(payload)

    provider_result = None
    provider_error = None
    # 12 Dec 2026: an Add may spend one PSA developer call (psa_developer_lookup; the day's cap applies).
    from . import psa_developer_lookup  # noqa: PLC0415
    psa_developer_lookup.allow_request(request, user, "SELLER_ADD")
    try:
        provider_result = await lookup_grading_certificate(
            payload.grading_company,
            payload.certificate_number,
        )
    except CertificateProviderConfigurationError:
        provider_error = "PROVIDER_NOT_CONFIGURED"
    except CertificateProviderUpstreamError:
        provider_error = "PROVIDER_UNAVAILABLE"

    effective_grade = payload.grade
    if provider_result is not None and provider_result.verified and provider_result.grade:
        if provider_result.grade.strip().casefold() != payload.grade.strip().casefold():
            raise HTTPException(
                status_code=409,
                detail="The slab label grade conflicts with the grading-provider certificate",
            )
        effective_grade = provider_result.grade.strip()

    async with user_connection(
        request.app.state.db_pool,
        user.user_id,
        request.state.request_id,
    ) as connection:
        await connection.execute(
            "select pg_advisory_xact_lock(hashtextextended($1,0))",
            f"collection-intake:{owner_id}:{request_key}",
        )
        existing = await connection.fetchrow(
            """
            select i.*
            from tcg.inventory_items i
            where i.owner_id=$1 and i.intake_request_key=$2
            """,
            owner_id,
            request_key,
        )
        if existing is not None:
            source_record = existing["source_record"] or {}
            if isinstance(source_record, str):
                try:
                    source_record = json.loads(source_record)
                except json.JSONDecodeError:
                    source_record = {}
            if (
                not isinstance(source_record, dict)
                or source_record.get("source") != OWNER_GRADED_SCAN_SOURCE
                or source_record.get("payload_hash") != payload_hash
            ):
                raise HTTPException(
                    status_code=409,
                    detail="Idempotency-Key was already used for a different graded intake",
                )
            catalogue = await connection.fetchrow(
                "select * from tcg.catalogue_products where id=$1",
                existing["catalogue_id"],
            )
            if catalogue is None:
                raise HTTPException(status_code=409, detail="Graded intake catalogue is missing")
            return jsonable_encoder(
                _owner_scan_inventory_payload(existing, catalogue, replayed=True)
            )

        # Rows this connection may see; a slab held by an account it cannot see
        # is still refused by the unique index below, with the same answer.
        already = await connection.fetchrow(
            EXISTING_CERTIFICATE_SQL, payload.grading_company, payload.certificate_number, owner_id,
        )
        if already is not None:
            raise slab_already_in_stock(dict(already), owner_id)

        catalogue = await connection.fetchrow(
            "select * from tcg.catalogue_products where id=$1",
            payload.selected_catalogue_id,
        )
        if catalogue is None:
            raise HTTPException(status_code=404, detail="Catalogue product not found")
        if catalogue["product_type"] != "CARD":
            raise HTTPException(status_code=422, detail="Graded intake supports cards only")

        if (
            provider_result is not None
            and provider_result.verified
            and provider_result.card_number
            and catalogue["card_number"]
            and _normalized_card_number(provider_result.card_number)
            != _normalized_card_number(catalogue["card_number"])
        ):
            raise HTTPException(
                status_code=409,
                detail="The selected card number conflicts with the grading-provider certificate",
            )

        try:
            validate_physical_state(
                product_type=catalogue["product_type"],
                condition=None,
                seal_status=None,
                grading_company=payload.grading_company,
                grade=effective_grade,
                certificate_number=payload.certificate_number,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        inventory_id = uuid4()
        inventory_code = f"INV-{inventory_id.hex.upper()}"
        physical_language = _collection_language(payload.language, catalogue["language"])
        provider_snapshot = (
            provider_result.model_dump(mode="json") if provider_result is not None else None
        )
        source_record = {
            "source": OWNER_GRADED_SCAN_SOURCE,
            "selected_catalogue_id": str(payload.selected_catalogue_id),
            "payload_hash": payload_hash,
            "seller_confirmed": True,
            "grading_provider": payload.grading_company,
            "certificate_number": payload.certificate_number,
            "provider_verification_status": (
                provider_result.status.value if provider_result is not None else provider_error
            ),
            "provider_verified": bool(provider_result and provider_result.verified),
            "provider_evidence": provider_snapshot,
        }

        try:
            inventory = await connection.fetchrow(
                """
                insert into tcg.inventory_items(
                    id,inventory_code,catalogue_id,owner_id,
                    condition,grading_company,grade,certificate_number,language,
                    identity_confirmed,status,intake_request_key,source_record,sale_intent
                ) values(
                    $1,$2,$3,$4,
                    null,$5,$6,$7,$8,
                    false,'DRAFT',$9,$10::jsonb,'PERSONAL_COLLECTION'
                )
                on conflict (intake_request_key) do nothing
                returning *
                """,
                inventory_id,
                inventory_code,
                payload.selected_catalogue_id,
                owner_id,
                payload.grading_company,
                effective_grade,
                payload.certificate_number,
                physical_language,
                request_key,
                json.dumps(source_record),
            )
        except asyncpg.UniqueViolationError as exc:
            if getattr(exc, "constraint_name", None) in {"inventory_items_grader_certificate_per_owner_unique",
                                                         "inventory_items_grader_certificate_unique"}:
                raise slab_already_in_stock(None, owner_id) from exc
            raise HTTPException(
                status_code=409,
                detail="This grading certificate is already linked to an inventory item",
            ) from exc

        if inventory is None:
            raise HTTPException(
                status_code=409,
                detail="Graded intake conflicted; refresh inventory before retrying",
            )

        valuation: dict | None = None
        valuation_error: str | None = None
        # Pricing uses the existing separate refresh operation. Missing evidence
        # or a provider failure must not delay or roll back collection admission.

        inventory = await connection.fetchrow(
            "select * from tcg.inventory_items where id=$1 and owner_id=$2",
            inventory_id,
            owner_id,
        )
        if inventory is None:
            raise HTTPException(status_code=409, detail="Graded inventory creation could not be verified")

        # 11 Dec 2026 (owner's option A, TCG_SLAB_CERT_VERIFIES_ENABLED, default off): a PSA/ACE record that agrees
        # on certificate, card and grade verifies the slab; anything else goes to the founder check as before.
        slab_verification = {"verified": False, "reason": "SWITCHED_OFF"}
        if slab_cert_verify.enabled():
            agrees, reason = slab_cert_verify.decide(
                provider_result, grading_company=payload.grading_company, grade=effective_grade,
                certificate_number=payload.certificate_number, catalogue=dict(catalogue))
            slab_verification = {"verified": False, "reason": reason}
            if agrees:
                verified_row = await slab_cert_verify.apply(connection, inventory_id=inventory_id, owner_id=owner_id,
                                                           user_id=user.user_id, result=provider_result)
                if verified_row is not None:
                    inventory = verified_row
                    slab_verification = {"verified": True, "reason": reason}
        # Owner decisions 5 Dec 2026: the grader's own photo of this slab (ACE page, PSA API) is saved with
        # its source as the slab's listing picture, only when the record matches the chosen card.
        slab_photo = {"saved": False, "reason": "NO_VERIFIED_RECORD"}
        if provider_result is not None and provider_result.verified:
            slab_photo = await save_official_slab_photo(
                connection, owner_id=owner_id, inventory_id=inventory_id, user_id=user.user_id,
                record=provider_result, card_name=str(catalogue["name"] or ""),
                card_number=str(catalogue["card_number"] or ""), grade=str(effective_grade or ""))

        response = _owner_scan_inventory_payload(
            inventory,
            catalogue,
            replayed=False,
            valuation=valuation,
            valuation_error=valuation_error,
        )
        response["certificate_verification"] = {
            "status": (
                provider_result.status.value if provider_result is not None else provider_error
            ),
            "verified": bool(provider_result and provider_result.verified),
            "requires_drop_rate_review": not slab_verification["verified"],
        }
        response["slab_verification"] = slab_verification
        response["slab_photo"] = {key: value for key, value in slab_photo.items() if key != "media_ids"}
        # Owner decision 5 Dec 2026: the grader photo is the slab's listing picture. After the answer is
        # sent, it is copied to our object store and its Shopify file is made from that copy.
        if background_tasks is not None and slab_photo.get("media_ids"):
            background_tasks.add_task(
                prepare_listing_photos, request.app.state.db_pool, media_ids=slab_photo["media_ids"],
                actor_user_id=user.user_id, request_id=str(request.state.request_id))
        # Owner decision, 5 Dec 2026: another account may hold the same slab. Nothing is refused; after the
        # answer is sent the founders are alerted and the new item is flagged (slab_certificate_alerts.py).
        if background_tasks is not None:
            background_tasks.add_task(
                check_cross_account_certificate, request.app.state.db_pool, inventory_id=inventory_id,
                owner_id=owner_id, inventory_code=inventory["inventory_code"],
                grading_company=payload.grading_company, certificate_number=payload.certificate_number,
                label=" ".join(part for part in (str(payload.grading_company or "").strip().upper(),
                                                 " ".join(str(payload.certificate_number or "").split())) if part))
        return jsonable_encoder(response)


def rejected_candidate_blocks_intake(candidate_id: object, hard_rejected: object, outcome: object) -> bool:
    """Whether a scan's ruled-out candidate stops the seller adding that card.

    A card the engine ruled out cannot be confirmed as one of its own
    suggestions, but the seller may still find it with catalogue search: the
    engine's gates can be wrong (2 Dec 2026: Pitch Black cards whose set total
    was misread were ruled out, then found by name, and every save was refused
    with no way forward). A search pick is the seller's own identification; the
    item is still restricted seller DRAFT inventory, never approved by this.
    """
    return candidate_id is not None and bool(hard_rejected) and outcome != "CORRECTED_BY_SEARCH"


@router.post("/recognition-intake", status_code=201)
async def owner_recognition_intake(
    payload: OwnerRecognitionIntakeRequest,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    access: Annotated[dict, Depends(require_owner_portal_request)],
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=96)],
) -> dict:
    """Create restricted seller-owned DRAFT inventory from a human-confirmed scan."""

    try:
        request_key = UUID(idempotency_key.strip())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Idempotency-Key must be a UUID") from exc

    owner_id = UUID(str(access["owner_id"]))
    payload_hash = _owner_scan_payload_hash(payload)

    async with user_connection(
        request.app.state.db_pool,
        user.user_id,
        request.state.request_id,
    ) as connection:
        await connection.execute(
            "select pg_advisory_xact_lock(hashtextextended($1,0))",
            f"collection-intake:{owner_id}:{request_key}",
        )
        existing = await connection.fetchrow(
            """
            select i.*
            from tcg.inventory_items i
            where i.owner_id=$1 and i.intake_request_key=$2
            """,
            owner_id,
            request_key,
        )
        if existing is not None:
            source_record = existing["source_record"] or {}
            if isinstance(source_record, str):
                try:
                    source_record = json.loads(source_record)
                except json.JSONDecodeError:
                    source_record = {}
            if (
                not isinstance(source_record, dict)
                or source_record.get("source") != OWNER_SCAN_SOURCE
                or source_record.get("payload_hash") != payload_hash
            ):
                raise HTTPException(
                    status_code=409,
                    detail="Idempotency-Key was already used for a different seller intake",
                )
            catalogue = await connection.fetchrow(
                "select * from tcg.catalogue_products where id=$1",
                existing["catalogue_id"],
            )
            if catalogue is None:
                raise HTTPException(status_code=409, detail="Seller intake catalogue is missing")
            return jsonable_encoder(
                _owner_scan_inventory_payload(existing, catalogue, replayed=True)
            )

        run = await connection.fetchrow(
            """
            select
                r.id,r.status,r.decision,r.top_catalogue_id,r.risk_flags,
                r.ai_observation->>'language' as read_language,
                r.ai_observation->>'name_english_guess' as read_english_name,
                c.id as candidate_id,c.catalogue_id,c.hard_rejected
            from tcg.recognition_runs r
            left join tcg.recognition_candidates c
              on c.run_id=r.id and c.catalogue_id=$3
            where r.id=$1
              and r.owner_id=$2
            order by c.rank nulls last
            limit 1
            """,
            payload.recognition_run_id,
            owner_id,
            payload.selected_catalogue_id,
        )
        if run is None:
            raise HTTPException(
                status_code=404,
                detail="Recognition run was not found for this seller",
            )
        if run["status"] not in {"EXACT_CANDIDATE", "NEEDS_REVIEW", "NO_MATCH", "FAILED"}:
            raise HTTPException(status_code=409, detail="Recognition run is not ready for confirmation")
        # Owner, 6 Dec 2026: a card read as Korean is recognised only, never added (not as another language either).
        # 7 Dec 2026, with TCG_KOREAN_COLLECTION_ENABLED: kept as its own Korean item (korean_collection.py).
        from .korean_collection import enabled as korean_collection_on  # noqa: PLC0415
        from .recognition import KOREAN_NOT_FOR_SALE, korean_recognise_only  # noqa: PLC0415
        read_korean = korean_recognise_only(run["read_language"])
        if read_korean and not korean_collection_on():
            raise HTTPException(status_code=409, detail=KOREAN_NOT_FOR_SALE)

        feedback = await connection.fetchrow(
            """
            select outcome,selected_catalogue_id
            from tcg.recognition_feedback
            where run_id=$1 and owner_id=$2
            order by created_at desc,id desc
            limit 1
            """,
            payload.recognition_run_id,
            owner_id,
        )
        if (
            feedback is None
            or feedback["outcome"] not in {
                "CONFIRMED_TOP",
                "CORRECTED_TO_CANDIDATE",
                "CORRECTED_BY_SEARCH",
            }
            or feedback["selected_catalogue_id"] != payload.selected_catalogue_id
        ):
            raise HTTPException(
                status_code=409,
                detail="Confirm or correct the recognition result before adding it to inventory",
            )
        # Video review 4 Dec: a scan whose recognition failed can still be added
        # with a card the seller found by search (never with a suggestion: a
        # failed scan has none).
        if run["status"] == "FAILED" and feedback["outcome"] != "CORRECTED_BY_SEARCH":
            raise HTTPException(status_code=409, detail="Recognition run is not ready for confirmation")
        if rejected_candidate_blocks_intake(run["candidate_id"], run["hard_rejected"], feedback["outcome"]):
            raise HTTPException(status_code=422, detail="A rejected recognition candidate cannot be added")
        if feedback["outcome"] != "CORRECTED_BY_SEARCH" and run["candidate_id"] is None:
            raise HTTPException(
                status_code=409,
                detail="Confirmed recognition candidate is no longer available",
            )

        catalogue = await connection.fetchrow(
            "select * from tcg.catalogue_products where id=$1",
            payload.selected_catalogue_id,
        )
        if catalogue is None:
            raise HTTPException(status_code=404, detail="Catalogue product not found")
        korean_twin_of = None
        if read_korean:
            # The seller confirmed the printing (often the Japanese one with the same number and name);
            # the item is its Korean twin: no picture, no price, never for sale.
            if catalogue["product_type"] != "CARD":
                raise HTTPException(status_code=422, detail="Only Korean cards can be kept; choose the card's printing.")
            from .korean_collection import korean_twin  # noqa: PLC0415
            korean_twin_of = catalogue["id"]
            catalogue = await korean_twin(connection, dict(catalogue), run["read_english_name"])
        verified_exact_sealed_identity = False
        if (
            catalogue["product_type"] in {"SEALED", "COLLECTION"}
            and run["decision"] == "EXACT_CANDIDATE"
            and run["top_catalogue_id"] == payload.selected_catalogue_id
            and feedback["outcome"] == "CONFIRMED_TOP"
        ):
            verified_exact_sealed_identity = bool(
                await connection.fetchval(
                    """
                    select exists(
                        select 1
                        from tcg.catalogue_product_profiles pr
                        join tcg.sealed_product_details sd
                          on sd.catalogue_id=pr.catalogue_id
                        where pr.catalogue_id=$1
                          and pr.collectible_type='SEALED'
                          and pr.identity_status='VERIFIED'
                          and sd.identity_status='VERIFIED'
                    )
                    """,
                    payload.selected_catalogue_id,
                )
            )
        try:
            validate_physical_state(
                product_type=catalogue["product_type"],
                condition=payload.condition,
                seal_status=payload.seal_status,
                grading_company=payload.grading_company,
                grade=payload.grade,
                certificate_number=payload.certificate_number,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        inventory_id = uuid4()
        inventory_code = f"INV-{inventory_id.hex.upper()}"
        physical_language = ("Korean" if korean_twin_of is not None
                             else _collection_language(payload.language, catalogue["language"]))
        source_record = {
            "source": OWNER_SCAN_SOURCE,
            "recognition_run_id": str(payload.recognition_run_id),
            "selected_catalogue_id": str(payload.selected_catalogue_id),
            "payload_hash": payload_hash,
            "seller_confirmed": True,
            "confirmation_source": feedback["outcome"],
            "canonical_identity_verified": verified_exact_sealed_identity,
            "identity_confirmation_basis": (
                "VERIFIED_EXACT_SEALED_MATCH"
                if verified_exact_sealed_identity
                else "SELLER_CONFIRMATION_PENDING_DROP_RATE_VERIFICATION"
            ),
        }
        signed = _scan_saw_signature(run.get("risk_flags"))
        if signed:
            source_record["signed_seen_by_scan"] = True
        if korean_twin_of is not None:
            source_record["korean_twin_of"] = str(korean_twin_of)

        inventory = await connection.fetchrow(
            """
            insert into tcg.inventory_items(
                id,inventory_code,catalogue_id,owner_id,
                condition,seal_status,grading_company,grade,certificate_number,language,
                identity_confirmed,status,intake_request_key,source_record,sale_intent,notes
            ) values(
                $1,$2,$3,$4,
                $5,$6,$7,$8,$9,$10,
                $11,'DRAFT',$12,$13::jsonb,'PERSONAL_COLLECTION',$14
            )
            on conflict (intake_request_key) do nothing
            returning *
            """,
            inventory_id,
            inventory_code,
            catalogue["id"],                  # the selected printing, or its Korean twin (7 Dec 2026)
            owner_id,
            payload.condition,
            payload.seal_status,
            payload.grading_company,
            payload.grade,
            payload.certificate_number,
            physical_language,
            verified_exact_sealed_identity,
            request_key,
            json.dumps(source_record),
            # 6 Dec 2026: notes is NOT NULL (default ''); None here failed every unsigned scan since #1345.
            SCAN_SIGNED_NOTE if signed else "",
        )
        if inventory is None:
            raise HTTPException(
                status_code=409,
                detail="Seller intake conflicted; refresh inventory before retrying",
            )

        valuation: dict | None = None
        valuation_error: str | None = None
        # Pricing uses the existing separate refresh operation. Missing evidence
        # or a provider failure must not delay or roll back collection admission.

        inventory = await connection.fetchrow(
            "select * from tcg.inventory_items where id=$1 and owner_id=$2",
            inventory_id,
            owner_id,
        )
        if inventory is None:
            raise HTTPException(status_code=409, detail="Seller inventory creation could not be verified")

        response = _owner_scan_inventory_payload(
            inventory,
            catalogue,
            replayed=False,
            valuation=valuation,
            valuation_error=valuation_error,
        )
        return jsonable_encoder(response)
