from __future__ import annotations

import json
import time
from collections import OrderedDict
from typing import Annotated
from urllib.parse import urljoin, urlparse
from uuid import UUID, uuid4

import asyncpg
import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import Response

from . import english_display
from .scan_photo_rule import scan_photo_sql
from .access_control import require_platform_admin_request
from .ownership import current_owner as _owner
from .auth import AuthenticatedUser, require_user
from .brands import brand_sql
from .channel_sync_wakeup import request_shopify_sync
from .inventory_display_groups import inventory_group_page
from .db import user_connection
from .physical_state import validate_physical_state
from .comic_identity import BOOK_CONDITIONS
from .manual_collectible_identity import FIGURE_CONDITIONS
from .inventory_reference_values import add_shared_reference_values
from .drop_rate_estimate_display import add_to_inventory_items
from .inventory_reference_media import add_shared_inventory_media, shared_media_assets, is_graded_item
from .r2_media import inventory_media_mirrors, verified_mirror_bytes
from .schemas import (
    BulkCostAllocation,
    InventoryApproval,
    InventoryPatch,
    PurchaseLotAllocation,
    PurchaseLotCreate,
    ReadinessIssue,
    SaleIntent,
)

router = APIRouter(prefix="/api/v1")

ACTIVE_INVENTORY_SQL = "i.status in ('DRAFT', 'INSPECTION', 'APPROVED')"
WORK_INVENTORY_SQL = f"({ACTIVE_INVENTORY_SQL}) and i.sale_intent='FOR_SALE'"
BRAND_SQL = brand_sql("p")
RAW_CARD_READY_SQL = """
    p.product_type = 'CARD'
    and i.grading_company is null
    and i.grade is null
    and i.condition is not null
    and btrim(i.condition) <> ''
    and i.seal_status is null
"""
GRADED_CARD_READY_SQL = """
    p.product_type = 'CARD'
    and i.grading_company is not null
    and btrim(i.grading_company) <> ''
    and i.grade is not null
    and btrim(i.grade) <> ''
    and (i.condition is null or btrim(i.condition) = '')
    and i.seal_status is null
"""
NON_CARD_READY_SQL = """
    p.product_type in ('SEALED', 'COLLECTION')
    and i.seal_status is not null
    and (i.condition is null or btrim(i.condition) = '')
    and i.grading_company is null
    and i.grade is null
"""
RAW_BOOK_READY_SQL = RAW_CARD_READY_SQL.replace("= 'CARD'", "= 'COMIC'") + (
    " and (i.certificate_number is null or btrim(i.certificate_number) = '')"
    " and i.condition in (" + ",".join("'" + value + "'" for value in sorted(BOOK_CONDITIONS)) + ")"
)
GRADED_BOOK_READY_SQL = GRADED_CARD_READY_SQL.replace("= 'CARD'", "= 'COMIC'") + """
    and case when i.grade ~ '^[0-9]+([.][0-9]+)?$'
        then i.grade::numeric between 0.5 and 10 else false end
"""
FIGURE_READY_SQL = """
    p.product_type = 'FIGURE'
    and i.grading_company is null and i.grade is null
    and (i.certificate_number is null or btrim(i.certificate_number) = '')
    and (i.seal_status is null or i.seal_status in ('SEALED', 'UNSEALED'))
    and i.condition in (""" + ",".join("'" + value + "'" for value in sorted(FIGURE_CONDITIONS)) + ")"
PHYSICAL_STATE_READY_SQL = f"""
    (({RAW_CARD_READY_SQL}) or ({GRADED_CARD_READY_SQL}) or ({NON_CARD_READY_SQL})
     or ({RAW_BOOK_READY_SQL}) or ({GRADED_BOOK_READY_SQL}) or ({FIGURE_READY_SQL}))
"""
READY_SQL = f"""
    ({PHYSICAL_STATE_READY_SQL})
    and i.storage_location_id is not null
    and (i.language is not null and btrim(i.language) <> '')
    and i.store_price_minor is not null
    and i.identity_confirmed
    and {ACTIVE_INVENTORY_SQL}
"""

INVENTORY_IMAGE_EXACT_HOSTS = {
    "assets.tcgdex.net",
    "en.onepiece-cardgame.com",
    "www.onepiece-cardgame.com",
    "onepiece-cardgame.com",
    "www.optcgapi.com",
    "optcgapi.com",
    "cdn.shopify.com",
    "cards.tcggraph.io",
    "cardtrader.com",
    "www.cardtrader.com",
    "www.dbs-cardgame.com",
    "narutocardgame.gg",
    # ACE's own certificate images (owner slab test 5 Dec 2026): proxied, never loaded directly.
    "collectible-images.ams3.cdn.digitaloceanspaces.com",
}
INVENTORY_IMAGE_ALLOWED_SUFFIXES = (
    ".shopifycdn.com",
    ".shopifycdn.net",
)

INVENTORY_IMAGE_DIRECT_EXACT_HOSTS = {
    "cdn.shopify.com",
    "assets.tcgdex.net",
}
INVENTORY_IMAGE_DIRECT_ALLOWED_SUFFIXES = (
    ".shopifycdn.com",
    ".shopifycdn.net",
)


INVENTORY_IMAGE_MAX_BYTES = 12 * 1024 * 1024
INVENTORY_IMAGE_MAX_REDIRECTS = 3
INVENTORY_IMAGE_CONTENT_TYPES = {
    "image/jpeg",
    "image/png",
    "image/webp",
}


def _inventory_image_source_allowed(url: str) -> bool:
    try:
        parsed = urlparse(url)
        if parsed.port not in (None, 443):
            return False
    except ValueError:
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    if (
        parsed.scheme != "https"
        or not host
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        return False
    return (
        host in INVENTORY_IMAGE_EXACT_HOSTS
        or any(host.endswith(suffix) for suffix in INVENTORY_IMAGE_ALLOWED_SUFFIXES)
    )


def _inventory_image_direct_browser_allowed(url: str) -> bool:
    """Allow direct browser loading only from explicitly trusted image hosts.

    These hosts are already permitted by Founder HQ CSP. All other provider
    URLs remain behind the authenticated bounded proxy.
    """

    try:
        parsed = urlparse(url)
        if parsed.port not in (None, 443):
            return False
    except ValueError:
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    if (
        parsed.scheme != "https"
        or not host
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        return False
    return (
        host in INVENTORY_IMAGE_DIRECT_EXACT_HOSTS
        or any(host.endswith(suffix) for suffix in INVENTORY_IMAGE_DIRECT_ALLOWED_SUFFIXES)
    )


def _inventory_image_direct_browser_url(url: str) -> str | None:
    """Return the preferred direct-browser URL for an explicitly trusted source."""

    clean = str(url or "").strip()
    if not _inventory_image_direct_browser_allowed(clean):
        return None
    parsed = urlparse(clean)
    if (parsed.hostname or "").lower().rstrip(".") == "assets.tcgdex.net":
        # TCGdex explicitly recommends low-quality WebP for grid-style displays.
        path = parsed.path
        if path.endswith("/high.webp"):
            path = path[: -len("/high.webp")] + "/low.webp"
            return parsed._replace(path=path).geturl()
    return clean


def _inventory_image_redirect_target(current_url: str, location: str) -> str | None:
    clean = str(location or "").strip()
    if not clean:
        return None
    try:
        target = urljoin(current_url, clean)
    except ValueError:
        return None
    return target if _inventory_image_source_allowed(target) else None


# Fetched image bytes by source URL. The route authorises the item and picks
# the URL before this cache is consulted, so it never decides who may see an
# image; it only stops re-downloading the same Shopify file on every tile
# (0.4 to 1.9 s each on the owner inventory page, 28 Nov 2026).
_INVENTORY_IMAGE_CACHE: "OrderedDict[str, tuple[float, bytes, str]]" = OrderedDict()
INVENTORY_IMAGE_CACHE_TTL = 3600.0
INVENTORY_IMAGE_CACHE_MAX_BYTES = 48 * 1024 * 1024
# Browsers may keep an owner's own image briefly; an approval change shows
# within this window.
INVENTORY_IMAGE_BROWSER_CACHE = "private, max-age=300"


def _cached_inventory_image(url: str) -> tuple[bytes, str] | None:
    entry = _INVENTORY_IMAGE_CACHE.get(url)
    if entry is None:
        return None
    if entry[0] < time.monotonic():
        _INVENTORY_IMAGE_CACHE.pop(url, None)
        return None
    _INVENTORY_IMAGE_CACHE.move_to_end(url)
    return entry[1], entry[2]


def _remember_inventory_image(url: str, content: bytes, content_type: str) -> None:
    _INVENTORY_IMAGE_CACHE[url] = (time.monotonic() + INVENTORY_IMAGE_CACHE_TTL, content, content_type)
    _INVENTORY_IMAGE_CACHE.move_to_end(url)
    total = sum(len(entry[1]) for entry in _INVENTORY_IMAGE_CACHE.values())
    while total > INVENTORY_IMAGE_CACHE_MAX_BYTES and _INVENTORY_IMAGE_CACHE:
        _, removed = _INVENTORY_IMAGE_CACHE.popitem(last=False)
        total -= len(removed[1])


async def _fetch_inventory_image(
    client: httpx.AsyncClient,
    url: str,
) -> tuple[bytes, str] | None:
    cached = _cached_inventory_image(url) if _inventory_image_source_allowed(url) else None
    if cached is not None:
        return cached
    fetched = await _download_inventory_image(client, url)
    if fetched is not None:
        _remember_inventory_image(url, *fetched)
    return fetched


async def _download_inventory_image(
    client: httpx.AsyncClient,
    url: str,
) -> tuple[bytes, str] | None:
    current = url
    for redirect_count in range(INVENTORY_IMAGE_MAX_REDIRECTS + 1):
        if not _inventory_image_source_allowed(current):
            return None
        try:
            async with client.stream("GET", current) as remote:
                if remote.status_code in {301, 302, 303, 307, 308}:
                    if redirect_count >= INVENTORY_IMAGE_MAX_REDIRECTS:
                        return None
                    target = _inventory_image_redirect_target(
                        current,
                        remote.headers.get("location", ""),
                    )
                    if target is None:
                        return None
                    current = target
                    continue
                if remote.status_code < 200 or remote.status_code >= 300:
                    return None

                content_type = (
                    remote.headers.get("content-type") or ""
                ).split(";", 1)[0].strip().lower()
                if content_type not in INVENTORY_IMAGE_CONTENT_TYPES:
                    return None

                content_length = remote.headers.get("content-length")
                if content_length:
                    try:
                        if int(content_length) > INVENTORY_IMAGE_MAX_BYTES:
                            return None
                    except ValueError:
                        return None

                chunks: list[bytes] = []
                size = 0
                async for chunk in remote.aiter_bytes():
                    size += len(chunk)
                    if size > INVENTORY_IMAGE_MAX_BYTES:
                        return None
                    chunks.append(chunk)
                content = b"".join(chunks)
                return (content, content_type) if content else None
        except httpx.HTTPError:
            return None
    return None


ISSUE_FILTERS = {
    "missing_cost": f"({WORK_INVENTORY_SQL}) and i.acquisition_cost_minor is null",
    "missing_condition": f"""({WORK_INVENTORY_SQL})
        and p.product_type in ('CARD', 'COMIC', 'FIGURE')
        and i.grading_company is null
        and i.grade is null
        and (i.condition is null or btrim(i.condition) = '')""",
    "missing_seal_status": f"""({WORK_INVENTORY_SQL})
        and p.product_type in ('SEALED', 'COLLECTION')
        and i.seal_status is null""",
    "missing_location": f"({WORK_INVENTORY_SQL}) and i.storage_location_id is null",
    "missing_language": f"({WORK_INVENTORY_SQL}) and (i.language is null or btrim(i.language) = '')",
    "missing_price": f"({WORK_INVENTORY_SQL}) and i.store_price_minor is null",
    "identity_unconfirmed": f"({WORK_INVENTORY_SQL}) and not i.identity_confirmed",
    "approval_ready": f"i.status in ('DRAFT', 'INSPECTION') and i.sale_intent='FOR_SALE' and ({READY_SQL})",
}


def _request_id(request: Request) -> str:
    return request.state.request_id



@router.get("/me")
async def me(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    async with user_connection(
        request.app.state.db_pool, user.user_id, _request_id(request)
    ) as connection:
        owner = await _owner(connection)
        return {"user_id": str(user.user_id), "owner": dict(owner)}


@router.get("/inventory/readiness")
async def inventory_readiness(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    async with user_connection(
        request.app.state.db_pool, user.user_id, _request_id(request)
    ) as connection:
        owner = await _owner(connection)
        row = await connection.fetchrow(
            f"""
            select
                count(*) filter (where {ACTIVE_INVENTORY_SQL})::int as total,
                count(*) filter (where {WORK_INVENTORY_SQL})::int as for_sale,
                count(*) filter (where i.sale_intent='PERSONAL_COLLECTION')::int as personal_collection,
                count(*) filter (where {ISSUE_FILTERS['missing_cost']})::int as missing_cost,
                count(*) filter (where {ISSUE_FILTERS['missing_condition']})::int as missing_condition,
                count(*) filter (where {ISSUE_FILTERS['missing_seal_status']})::int as missing_seal_status,
                count(*) filter (where {ISSUE_FILTERS['missing_location']})::int as missing_location,
                count(*) filter (where {ISSUE_FILTERS['missing_language']})::int as missing_language,
                count(*) filter (where {ISSUE_FILTERS['missing_price']})::int as missing_price,
                count(*) filter (where {ISSUE_FILTERS['identity_unconfirmed']})::int as identity_unconfirmed,
                count(*) filter (where i.status = 'APPROVED' and i.sale_intent='FOR_SALE')::int as approved,
                count(*) filter (where {ISSUE_FILTERS['approval_ready']})::int as approval_ready
            from tcg.inventory_items i
            join tcg.catalogue_products p on p.id = i.catalogue_id
            where i.owner_id = $1
            """,
            owner["id"],
        )
        return jsonable_encoder(dict(row))


@router.get("/inventory/brands")
async def inventory_brands(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    async with user_connection(
        request.app.state.db_pool, user.user_id, _request_id(request)
    ) as connection:
        owner = await _owner(connection)
        rows = await connection.fetch(
            f"""
            select {BRAND_SQL} as brand, count(*)::int as count
            from tcg.inventory_items i
            join tcg.catalogue_products p on p.id = i.catalogue_id
            where i.owner_id = $1
            group by 1
            order by 1
            """,
            owner["id"],
        )
        return jsonable_encoder({"items": [dict(row) for row in rows]})


@router.get("/inventory")
async def list_inventory(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    search: str | None = Query(default=None, max_length=200),
    status_filter: str | None = Query(default=None, alias="status", max_length=30),
    brand_filter: str | None = Query(default=None, alias="brand", max_length=80),
    sale_intent_filter: SaleIntent | None = Query(default=None, alias="sale_intent"),
    issue: ReadinessIssue | None = Query(default=None),
    storage_location_id: UUID | None = Query(default=None),
    unlocated: bool = Query(default=False),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    group_copies: bool = False,
) -> dict:
    if storage_location_id is not None and unlocated:
        raise HTTPException(
            status_code=422,
            detail="Choose either a storage location or unlocated inventory, not both",
        )

    search_value = (search or "").strip()
    async with user_connection(
        request.app.state.db_pool, user.user_id, _request_id(request)
    ) as connection:
        owner = await _owner(connection)
        params: list[object] = [owner["id"]]
        filters = ["i.owner_id = $1"]

        if search_value:
            params.append(f"%{search_value}%")
            index = len(params)
            # English names find Japanese cards too (19 Dec 2026; english_display, switch off by default).
            english = ""
            english_ids = (await english_display.catalogue_search_ids(connection, search_value))[0]
            if english_ids:
                params.append(english_ids)
                english = f" or p.id = any(${len(params)}::uuid[])"
            filters.append(
                f"""(
                    i.inventory_code ilike ${index}
                    or p.name ilike ${index}
                    or p.set_name ilike ${index}
                    or coalesce(p.card_number, '') ilike ${index}
                    or p.game ilike ${index}
                    or coalesce(i.location, '') ilike ${index}{english}
                )"""
            )
        if status_filter:
            params.append(status_filter)
            filters.append(f"i.status = ${len(params)}")
        if brand_filter:
            params.append(brand_filter.strip())
            filters.append(f"({BRAND_SQL}) = ${len(params)}")
        if sale_intent_filter:
            params.append(sale_intent_filter)
            filters.append(f"i.sale_intent = ${len(params)}")
        if issue:
            filters.append(ISSUE_FILTERS[issue])
        if storage_location_id is not None:
            params.append(storage_location_id)
            filters.append(f"i.storage_location_id = ${len(params)}")
        if unlocated:
            filters.append("i.storage_location_id is null")

        where = " and ".join(filters)
        copy_total = None
        if group_copies:
            total, copy_total, group_ids = await inventory_group_page(
                connection, where, params, limit, offset
            )
            params.append(group_ids)
            where += f" and i.id=any(${len(params)}::uuid[])"
        else:
            total = await connection.fetchval(
                f"""select count(*) from tcg.inventory_items i
                join tcg.catalogue_products p on p.id = i.catalogue_id where {where}""",
                *params,
            )

        pagination = "" if group_copies else f"limit ${len(params)+1} offset ${len(params)+2}"
        if not group_copies:
            params.extend([limit, offset])
        rows = await connection.fetch(
            f"""
            select
                i.id, i.inventory_code, i.acquisition_cost_minor, i.acquisition_date,
                i.currency, i.condition, i.seal_status, i.grading_company, i.grade,
                i.certificate_number, i.language, i.location, i.storage_location_id,
                sl.code as storage_location_code, sl.label as storage_location_label,
                i.store_price_minor, i.market_value_minor, i.recommended_retail_minor,
                i.imported_valuation_minor, i.imported_valuation_date,
                i.imported_price_override_minor, i.identity_confirmed, i.status,
                i.sale_intent, i.notes, i.version, i.created_at, i.updated_at, i.purchase_lot_id,
                pl.lot_code as purchase_lot_code,
                p.id as catalogue_id, p.product_type, p.game, {BRAND_SQL} as brand,
                p.name, p.set_name, p.card_number, p.variant, p.rarity,
                p.language as catalogue_language,
                media.card_image_url, media.card_image_shopify_cdn_url,
                media.card_image_public_source_url,
                media.card_image_approval_status,
                media.card_image_source_provider, media.card_image_scope,
                eil.state as ebay_state, eil.listing_id as ebay_listing_id,
                eil.offer_id as ebay_offer_id, eil.listed_price_minor as ebay_price_minor,
                eil.last_error_code as ebay_error_code
            from tcg.inventory_items i
            join tcg.catalogue_products p on p.id = i.catalogue_id
            left join tcg.purchase_lots pl on pl.id = i.purchase_lot_id
            left join tcg.storage_locations sl on sl.id = i.storage_location_id
            left join lateral (
                select
                    coalesce(ma.shopify_cdn_url, ma.public_source_url) as card_image_url,
                    ma.shopify_cdn_url as card_image_shopify_cdn_url,
                    ma.public_source_url as card_image_public_source_url,
                    ma.approval_status as card_image_approval_status,
                    ma.source_provider as card_image_source_provider,
                    ma.scope as card_image_scope
                from tcg.media_assets ma
                where ma.side='FRONT'
                  and ma.source_status='ACTIVE'
                  and ma.rights_status='VERIFIED'
                  and ma.approval_status in ('PENDING','APPROVED')
                  and coalesce(ma.shopify_cdn_url,ma.public_source_url) is not null
                  -- Owner rule 21 Dec 2026: a scan photo is never shown outside the scanner.
                  and not {scan_photo_sql("ma")}
                  and (
                    (ma.scope='INVENTORY_ITEM' and ma.inventory_id=i.id)
                    or
                    (ma.scope='CANONICAL_CARD' and ma.catalogue_id=p.id)
                  )
                order by
                    case when ma.scope='INVENTORY_ITEM' then 0 else 1 end,
                    case ma.approval_status when 'APPROVED' then 0 else 1 end,
                    ma.created_at desc
                limit 1
            ) media on true
            left join tcg.ebay_inventory_links eil on eil.inventory_id = i.id
            where {where}
            order by i.updated_at desc, i.inventory_code
            {pagination}
            """,
            *params,
        )
        items: list[dict[str, object]] = []
        for row in rows:
            item = dict(row)
            direct_cdn_url = str(item.pop("card_image_shopify_cdn_url", "") or "").strip()
            direct_public_url = str(
                item.pop("card_image_public_source_url", "") or ""
            ).strip()
            direct_url = (
                _inventory_image_direct_browser_url(direct_cdn_url)
                or _inventory_image_direct_browser_url(direct_public_url)
                or ""
            )
            item["card_image_direct_url"] = direct_url or None
            # Backwards-compatible alias for the first fast-path rollout.
            item["card_image_cdn_url"] = direct_url or None
            items.append(item)

        from .owner_inventory import add_reference_artwork
        await add_reference_artwork(connection, items)
        await add_shared_inventory_media(connection, items)
        await add_shared_reference_values(connection, items)
        # Founder inventory: a Drop Rate estimate beside an empty value, labelled on that screen.
        await add_to_inventory_items(connection, items)
        # Football copies: their printing's figure, display only (TCG_FOOTBALL_PRICES_DISPLAY_ENABLED).
        from .football_prices import add_to_held_items
        await add_to_held_items(connection, items)
        # English words for Japanese cards (19 Dec 2026; english_display, switch off by default).
        items = await english_display.overlay(connection, items)
        return jsonable_encoder(
            {"owner": dict(owner), "total": total, "limit": limit,
             "offset": offset, "items": items, "grouped": group_copies,
             "copy_total": copy_total if group_copies else total}
        )



@router.get("/inventory/{inventory_id}/image")
async def inventory_card_image(
    inventory_id: UUID,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> Response:
    """Proxy the best currently-eligible inventory image through Drop Rate.

    Shared by Founder HQ and Seller Hub. Authorize the physical item first;
    canonical artwork follows catalogue identity, never its uploader's account.
    Only approved canonical artwork is shared across owners. A holder may still
    preview their own physical-copy media; pending catalogue art stays in review. No publication approval,
    inventory duplication, or foreign physical-photo access is implied.
    """

    async with user_connection(
        request.app.state.db_pool, user.user_id, _request_id(request)
    ) as connection:
        owner = await _owner(connection)
        item = await connection.fetchrow(
            """
            select i.id, i.catalogue_id, i.language, i.grading_company, i.grade, i.certificate_number
            from tcg.inventory_items i
            where i.id = $1 and i.owner_id = $2
            """,
            inventory_id, owner["id"],
        )
        if item is None:
            raise HTTPException(status_code=404, detail="Inventory item not found")

        assets = await shared_media_assets(connection, [inventory_id])
        if is_graded_item(dict(item)):
            assets = [asset for asset in assets if asset['scope'] == 'INVENTORY_ITEM'
                      and asset.get('capture_context') == 'GRADED_SLAB']
        mirrors = await inventory_media_mirrors(connection, assets)
        # Library fallback is resolved by the same exact-reference rules used in
        # both list/detail responses. No uploader/account rule for catalogue art.
        reference_item = dict(item)

    async def reference_response():
        if is_graded_item(reference_item):
            return None
        from .owner_inventory import add_reference_artwork
        async with user_connection(request.app.state.db_pool, user.user_id, _request_id(request)) as connection:
            current_owner = await _owner(connection)
            visible = await connection.fetchval("select exists(select 1 from tcg.inventory_items where id=$1 and owner_id=$2)", inventory_id, current_owner["id"])
            if not visible:
                raise HTTPException(404, "Inventory item not found")
            await add_reference_artwork(connection, [reference_item])
        if reference_item.get("reference_image_url"):
            from .catalogue_artwork import reference_thumbnail
            payload = await reference_thumbnail(reference_item["reference_image_url"])
            if payload:
                return Response(payload.data, media_type=payload.content_type, headers={
                    "Cache-Control": INVENTORY_IMAGE_BROWSER_CACHE, "Vary": "Authorization",
                    "X-Content-Type-Options": "nosniff", "X-Drop-Rate-Media-Scope": "CATALOGUE_REFERENCE",
                })
        return None

    if not assets:
        fallback = await reference_response()
        if fallback is not None:
            return fallback
        raise HTTPException(status_code=404, detail="No verified artwork is available for this exact printing")

    timeout = httpx.Timeout(10.0, connect=5.0)
    headers = {"User-Agent": "DropRateInventory/1.0"}
    failures: list[str] = []
    async with httpx.AsyncClient(
        timeout=timeout,
        follow_redirects=False,
        headers=headers,
    ) as client:
        for asset in assets:
            # Preserve physical-photo priority and the existing approval checks.
            # A mirror is only a verified byte copy of this exact source asset.
            mirrored = await verified_mirror_bytes(mirrors.get(str(asset['id'])))
            if mirrored is not None:
                return Response(content=mirrored, media_type="image/webp", headers={
                    "X-Drop-Rate-Media-Id": str(asset["id"]),
                    "X-Drop-Rate-Media-Provider": str(asset["source_provider"] or ""),
                    "X-Drop-Rate-Media-Scope": str(asset["scope"]),
                    "Cache-Control": INVENTORY_IMAGE_BROWSER_CACHE, "Vary": "Authorization",
                    "X-Content-Type-Options": "nosniff",
                })
            urls: list[str] = []
            for candidate in (asset["shopify_cdn_url"], asset["public_source_url"]):
                clean = str(candidate or "").strip()
                if clean and clean not in urls:
                    urls.append(clean)

            for image_url in urls:
                if not _inventory_image_source_allowed(image_url):
                    failures.append(f"{asset['id']}: blocked image host")
                    continue
                fetched = await _fetch_inventory_image(client, image_url)
                if fetched is None:
                    failures.append(f"{asset['id']}: image fetch rejected or failed")
                    continue
                content, content_type = fetched
                return Response(
                    content=content,
                    media_type=content_type,
                    headers={
                        "X-Drop-Rate-Media-Id": str(asset["id"]),
                        "X-Drop-Rate-Media-Provider": str(asset["source_provider"] or ""),
                        "X-Drop-Rate-Media-Scope": str(asset["scope"]),
                        "Cache-Control": INVENTORY_IMAGE_BROWSER_CACHE,
                        "Vary": "Authorization",
                        "X-Content-Type-Options": "nosniff",
                    },
                )

    fallback = await reference_response()
    if fallback is not None:
        return fallback
    raise HTTPException(
        status_code=502,
        detail={
            "message": "Assigned image sources could not be loaded",
            "attempts": failures[:10],
        },
    )

@router.patch("/inventory/{inventory_id}", dependencies=[Depends(require_platform_admin_request)])
async def update_inventory(
    inventory_id: UUID,
    payload: InventoryPatch,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    values = payload.model_dump(exclude_unset=True)
    expected_version = values.pop("version")
    if not values:
        raise HTTPException(status_code=422, detail="At least one editable field is required")
    if "location" in values:
        raise HTTPException(
            status_code=422,
            detail="Physical location must be changed using a registered storage location",
        )

    async with user_connection(
        request.app.state.db_pool, user.user_id, _request_id(request)
    ) as connection:
        owner = await _owner(connection)
        current_item = await connection.fetchrow(
            """
            select
                i.status, i.version, i.condition, i.seal_status,
                i.grading_company, i.grade, i.certificate_number,
                p.product_type
            from tcg.inventory_items i
            join tcg.catalogue_products p on p.id = i.catalogue_id
            where i.id = $1 and i.owner_id = $2
            """,
            inventory_id, owner["id"],
        )
        if current_item is None:
            raise HTTPException(status_code=404, detail="Inventory item not found")
        if current_item["status"] == "SOLD":
            raise HTTPException(status_code=409, detail="Sold inventory is immutable; use the refund/return workflow")
        if current_item["status"] == "RESERVED":
            raise HTTPException(status_code=409, detail="Reserved inventory is immutable; use the reservation workflow")

        physical_fields = {
            field: values.get(field, current_item[field])
            for field in (
                "condition",
                "seal_status",
                "grading_company",
                "grade",
                "certificate_number",
            )
        }
        try:
            validate_physical_state(
                product_type=current_item["product_type"],
                **physical_fields,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        if "storage_location_id" in values and values["storage_location_id"] is not None:
            visible_location = await connection.fetchrow(
                """
                select id, active from tcg.storage_locations
                where id = $1 and owner_id = $2
                """,
                values["storage_location_id"],
                owner["id"],
            )
            if visible_location is None:
                raise HTTPException(status_code=404, detail="Storage location not found")
            if not visible_location["active"]:
                raise HTTPException(status_code=422, detail="Cannot assign inventory to an inactive location")

        assignments: list[str] = []
        params: list[object] = [inventory_id, owner["id"], expected_version]
        for column, value in values.items():
            params.append(value)
            assignments.append(f"{column} = ${len(params)}")
        assignments.extend(["version = version + 1", "updated_at = now()"])
        row = await connection.fetchrow(
            f"""update tcg.inventory_items set {', '.join(assignments)}
            where id = $1 and owner_id = $2 and version = $3 returning *""",
            *params,
        )
        if row is None:
            visible = await connection.fetchval(
                "select version from tcg.inventory_items where id = $1 and owner_id = $2",
                inventory_id, owner["id"],
            )
            if visible is None:
                raise HTTPException(status_code=404, detail="Inventory item not found")
            raise HTTPException(status_code=409, detail={
                "message": "Inventory item changed", "current_version": visible,
            })
        result = jsonable_encoder(dict(row))
    request_shopify_sync(request)
    return result


@router.post("/inventory/{inventory_id}/approve", dependencies=[Depends(require_platform_admin_request)])
async def approve_inventory(
    inventory_id: UUID,
    payload: InventoryApproval,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    async with user_connection(
        request.app.state.db_pool, user.user_id, _request_id(request)
    ) as connection:
        owner = await _owner(connection)
        item = await connection.fetchrow(
            """
            select i.*, p.product_type
            from tcg.inventory_items i
            join tcg.catalogue_products p on p.id = i.catalogue_id
            where i.id = $1 and i.owner_id = $2
            for update of i
            """,
            inventory_id, owner["id"],
        )
        if item is None:
            raise HTTPException(status_code=404, detail="Inventory item not found")
        if item["version"] != payload.version:
            raise HTTPException(status_code=409, detail={
                "message": "Inventory item changed", "current_version": item["version"],
            })
        if item["status"] == "SOLD":
            raise HTTPException(status_code=409, detail="Sold inventory cannot be approved again")
        if item["status"] == "RESERVED":
            raise HTTPException(status_code=409, detail="Reserved inventory cannot be approved; release its reservation first")
        try:
            validate_physical_state(
                product_type=item["product_type"],
                condition=item["condition"],
                seal_status=item["seal_status"],
                grading_company=item["grading_company"],
                grade=item["grade"],
                certificate_number=item["certificate_number"],
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        missing = []
        if item["product_type"] in {"CARD", "COMIC"}:
            is_graded = bool((item["grading_company"] or "").strip() and (item["grade"] or "").strip())
            if not is_graded and not (item["condition"] or "").strip():
                missing.append("book condition" if item["product_type"] == "COMIC" else "raw card condition")
        elif item["product_type"] == "FIGURE":
            if not (item["condition"] or "").strip():
                missing.append("figure condition")
        elif item["seal_status"] is None:
            missing.append("seal status")
        if item["storage_location_id"] is None: missing.append("registered storage location")
        if not (item["language"] or "").strip(): missing.append("language")
        if item["store_price_minor"] is None: missing.append("store price")
        if not item["identity_confirmed"]: missing.append("identity confirmation")
        if item["status"] == "WITHDRAWN": missing.append("active status")
        if missing:
            raise HTTPException(status_code=422, detail={
                "message": "Item is not ready for approval", "missing": missing,
            })
        row = await connection.fetchrow(
            """update tcg.inventory_items
            set status = 'APPROVED', version = version + 1, updated_at = now()
            where id = $1 and owner_id = $2 and version = $3 returning *""",
            inventory_id, owner["id"], payload.version,
        )
        result = jsonable_encoder(dict(row))
    request_shopify_sync(request)
    return result


@router.post("/inventory/bulk-cost", dependencies=[Depends(require_platform_admin_request)])
async def allocate_bulk_cost(
    payload: BulkCostAllocation,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    async with user_connection(
        request.app.state.db_pool, user.user_id, _request_id(request)
    ) as connection:
        owner = await _owner(connection)
        ids = [item.inventory_id for item in payload.items]
        rows = await connection.fetch(
            """select id, version, status from tcg.inventory_items
            where owner_id = $1 and id = any($2::uuid[]) order by id for update""",
            owner["id"], ids,
        )
        if len(rows) != len(ids):
            raise HTTPException(status_code=404, detail="One or more inventory items were not found")
        locked = [str(row["id"]) for row in rows if row["status"] in {"SOLD", "RESERVED"}]
        if locked:
            raise HTTPException(status_code=409, detail={
                "message": "Acquisition cost cannot be changed while inventory is sold or reserved",
                "items": locked,
            })
        current = {row["id"]: row["version"] for row in rows}
        stale = [
            {"inventory_id": str(item.inventory_id), "current_version": current[item.inventory_id]}
            for item in payload.items if current[item.inventory_id] != item.version
        ]
        if stale:
            raise HTTPException(status_code=409, detail={
                "message": "One or more inventory items changed", "items": stale,
            })
        updated = []
        for item in payload.items:
            row = await connection.fetchrow(
                """update tcg.inventory_items
                set acquisition_cost_minor = $1, acquisition_date = $2,
                    version = version + 1, updated_at = now()
                where id = $3 and owner_id = $4 and version = $5
                returning id, inventory_code, acquisition_cost_minor, acquisition_date, version""",
                item.acquisition_cost_minor, payload.acquisition_date,
                item.inventory_id, owner["id"], item.version,
            )
            updated.append(dict(row))
        return jsonable_encoder({
            "total_cost_minor": payload.total_cost_minor,
            "updated_count": len(updated), "items": updated,
        })


@router.get("/purchase-lots", dependencies=[Depends(require_platform_admin_request)])
async def list_purchase_lots(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    async with user_connection(
        request.app.state.db_pool, user.user_id, _request_id(request)
    ) as connection:
        owner = await _owner(connection)
        rows = await connection.fetch(
            """
            select
                pl.id, pl.lot_code, pl.description, pl.source, pl.purchase_date,
                pl.purchase_price_minor, pl.fees_minor, pl.shipping_minor,
                pl.total_cost_minor, pl.currency, pl.allocation_method, pl.notes,
                pl.version, pl.created_at, pl.updated_at,
                count(i.id)::int as item_count,
                coalesce(sum(i.acquisition_cost_minor), 0)::bigint as allocated_cost_minor,
                (pl.total_cost_minor - coalesce(sum(i.acquisition_cost_minor), 0))::bigint
                    as remaining_cost_minor
            from tcg.purchase_lots pl
            left join tcg.inventory_items i on i.purchase_lot_id = pl.id
            where pl.owner_id = $1
            group by pl.id
            order by pl.created_at desc
            """,
            owner["id"],
        )
        return jsonable_encoder({"items": [dict(row) for row in rows]})


@router.post("/purchase-lots", status_code=201, dependencies=[Depends(require_platform_admin_request)])
async def create_purchase_lot(
    payload: PurchaseLotCreate,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    async with user_connection(
        request.app.state.db_pool, user.user_id, _request_id(request)
    ) as connection:
        owner = await _owner(connection)
        lot_id = uuid4()
        year = payload.purchase_date.year if payload.purchase_date else 0
        prefix = str(year) if year else "UNDATED"
        lot_code = f"LOT-{prefix}-{lot_id.hex[:8].upper()}"
        row = await connection.fetchrow(
            """
            insert into tcg.purchase_lots(
                id, owner_id, lot_code, description, source, purchase_date,
                purchase_price_minor, fees_minor, shipping_minor, currency,
                allocation_method, notes
            ) values ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
            returning *
            """,
            lot_id, owner["id"], lot_code, payload.description, payload.source,
            payload.purchase_date, payload.purchase_price_minor, payload.fees_minor,
            payload.shipping_minor, payload.currency, payload.allocation_method,
            payload.notes,
        )
        return jsonable_encoder(dict(row))


@router.post("/purchase-lots/{lot_id}/allocate", dependencies=[Depends(require_platform_admin_request)])
async def allocate_purchase_lot(
    lot_id: UUID,
    payload: PurchaseLotAllocation,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    async with user_connection(
        request.app.state.db_pool, user.user_id, _request_id(request)
    ) as connection:
        owner = await _owner(connection)
        lot = await connection.fetchrow(
            """select * from tcg.purchase_lots
            where id = $1 and owner_id = $2 for update""",
            lot_id, owner["id"],
        )
        if lot is None:
            raise HTTPException(status_code=404, detail="Purchase lot not found")
        if lot["version"] != payload.version:
            raise HTTPException(status_code=409, detail={
                "message": "Purchase lot changed", "current_version": lot["version"],
            })

        ids = [item.inventory_id for item in payload.items]
        rows = await connection.fetch(
            """select id, version, purchase_lot_id, status from tcg.inventory_items
            where owner_id = $1 and id = any($2::uuid[]) order by id for update""",
            owner["id"], ids,
        )
        if len(rows) != len(ids):
            raise HTTPException(status_code=404, detail="One or more inventory items were not found")
        locked = [str(row["id"]) for row in rows if row["status"] in {"SOLD", "RESERVED"}]
        if locked:
            raise HTTPException(status_code=409, detail={
                "message": "Sold or reserved inventory cannot be reallocated to a purchase lot",
                "items": locked,
            })

        current = {row["id"]: row for row in rows}
        stale = [
            {"inventory_id": str(item.inventory_id), "current_version": current[item.inventory_id]["version"]}
            for item in payload.items
            if current[item.inventory_id]["version"] != item.version
        ]
        if stale:
            raise HTTPException(status_code=409, detail={
                "message": "One or more inventory items changed", "items": stale,
            })

        conflicts = [
            str(item.inventory_id) for item in payload.items
            if current[item.inventory_id]["purchase_lot_id"] not in (None, lot_id)
        ]
        if conflicts:
            raise HTTPException(status_code=409, detail={
                "message": "One or more inventory items already belong to another purchase lot",
                "items": conflicts,
            })

        existing_other_cost = await connection.fetchval(
            """select coalesce(sum(acquisition_cost_minor), 0)
            from tcg.inventory_items
            where purchase_lot_id = $1 and not (id = any($2::uuid[]))""",
            lot_id, ids,
        )
        proposed_cost = sum(item.acquisition_cost_minor for item in payload.items)
        final_allocated_cost = existing_other_cost + proposed_cost
        if final_allocated_cost > lot["total_cost_minor"]:
            raise HTTPException(status_code=422, detail={
                "message": "Allocation exceeds purchase lot total",
                "total_cost_minor": lot["total_cost_minor"],
                "proposed_allocated_cost_minor": final_allocated_cost,
            })

        updated = []
        for item in payload.items:
            row = await connection.fetchrow(
                """update tcg.inventory_items
                set purchase_lot_id = $1, acquisition_cost_minor = $2,
                    acquisition_date = $3, currency = $4,
                    version = version + 1, updated_at = now()
                where id = $5 and owner_id = $6 and version = $7
                returning id, inventory_code, purchase_lot_id,
                    acquisition_cost_minor, acquisition_date, currency, version""",
                lot_id, item.acquisition_cost_minor, lot["purchase_date"],
                lot["currency"], item.inventory_id, owner["id"], item.version,
            )
            updated.append(dict(row))

        lot_row = await connection.fetchrow(
            """update tcg.purchase_lots
            set version = version + 1, updated_at = now()
            where id = $1 and owner_id = $2 and version = $3
            returning *""",
            lot_id, owner["id"], payload.version,
        )
        return jsonable_encoder({
            "lot": dict(lot_row),
            "allocated_cost_minor": final_allocated_cost,
            "remaining_cost_minor": lot["total_cost_minor"] - final_allocated_cost,
            "updated_count": len(updated),
            "items": updated,
        })


@router.post("/automation/inventory-review", dependencies=[Depends(require_platform_admin_request)])
async def inventory_review(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=96)],
) -> dict:
    run_key = idempotency_key.strip()
    if not run_key:
        raise HTTPException(status_code=422, detail="Idempotency-Key cannot be blank")
    async with user_connection(
        request.app.state.db_pool, user.user_id, _request_id(request)
    ) as connection:
        owner = await _owner(connection)
        existing = await connection.fetchrow(
            """select id, result, created_at from tcg.automation_runs
            where owner_id = $1 and job_type = 'INVENTORY_REVIEW' and run_key = $2""",
            owner["id"], run_key,
        )
        if existing is not None:
            return jsonable_encoder({"run_id": existing["id"], "created_at": existing["created_at"], "replayed": True, "result": existing["result"]})
        counts = await connection.fetchrow(
            """select count(*) filter (where status in ('DRAFT', 'INSPECTION', 'APPROVED'))::int as total_items,
            count(*) filter (where status in ('DRAFT', 'INSPECTION', 'APPROVED') and acquisition_cost_minor is null)::int as missing_acquisition_cost,
            count(*) filter (where status in ('DRAFT', 'INSPECTION', 'APPROVED') and (location is null or btrim(location) = ''))::int as missing_location,
            count(*) filter (where status in ('DRAFT', 'INSPECTION', 'APPROVED') and store_price_minor is null)::int as missing_store_price,
            count(*) filter (where status in ('DRAFT', 'INSPECTION', 'APPROVED') and not identity_confirmed)::int as identity_unconfirmed
            from tcg.inventory_items where owner_id = $1""", owner["id"],
        )
        result = dict(counts)
        try:
            created = await connection.fetchrow(
                """insert into tcg.automation_runs(owner_id, job_type, run_key, result)
                values ($1, 'INVENTORY_REVIEW', $2, $3::jsonb) returning id, created_at""",
                owner["id"], run_key, json.dumps(result),
            )
        except asyncpg.UniqueViolationError:
            created = await connection.fetchrow(
                """select id, created_at, result from tcg.automation_runs
                where owner_id = $1 and job_type = 'INVENTORY_REVIEW' and run_key = $2""",
                owner["id"], run_key,
            )
            return jsonable_encoder({"run_id": created["id"], "created_at": created["created_at"], "replayed": True, "result": created["result"]})
        return jsonable_encoder({"run_id": created["id"], "created_at": created["created_at"], "replayed": False, "result": result})

