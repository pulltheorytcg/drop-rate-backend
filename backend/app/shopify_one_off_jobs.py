"""Founder-only routes for two one-off Shopify jobs, run from the signed-in app.

Both jobs already exist as command-line scripts that need the production
database URL and Shopify credentials, which only the Railway service holds.
These routes run the *same* functions inside the API, with the server's own
configured Shopify client, so the founder can run each step (dry run, a small
first apply, then the rest) as separate deliberate actions:

* SEO text re-sync (``shopify_seo_resync.resync_seo_text``; script
  ``backend/scripts/resync_shopify_seo_text.py``): same pacing, retries,
  read-back verification and stop-on-mismatch as the script.
* Small listing pictures (``listing_image_backfill.run_backfill``; script
  ``backend/scripts/fix_small_listing_images.py``): same checks, upload,
  read-back and Google channel re-check as the script.

Rules (CLAUDE.md §2, §11):

* Platform admin only (``require_platform_admin_request`` on the router, the
  dependency the eBay fee backfill routes use).
* Reports are dry runs: they read the database in a read-only snapshot (SEO)
  or the script's own read-only planning (pictures) and never write to Shopify.
* Apply needs an exact confirmation word and names the products; only those
  products are touched (SEO: at most 50 per call; pictures: at most 10).
* A bounded time budget: no new product (or picture step) is started after
  ``*_TIME_BUDGET_SECONDS``, and a retry wait that would pass it is not begun.
  A step already started is finished and verified, so a request stays near
  60 s and the response says how many products were not reached.
* Every product the apply step changed (or tried to) gets one
  ``tcg.marketplace_audit_events`` row per linked inventory item, written as
  the signed-in founder straight after that product.
* Nothing here runs automatically or on a schedule. No route changes price,
  stock or publication. Only the Plan 30 listing re-sync (12 Dec 2026)
  changes title, description and handle (Shopify keeps a redirect from the
  old address), and with ``scope=description`` (30 Dec 2026) the description
  only; copy-groups/refresh rewrites only ``drop_rate.copy_handles``.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal, Mapping
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field, StringConstraints, model_validator

from .access_control import require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .listing_image_backfill import MAX_PRODUCTS, run_backfill
from .settings import get_settings
from .shopify_client import ShopifyAdminClient, ShopifyApiError
from .shopify_copy_groups import sync_shopify_copy_group_metadata
from .shopify_google_channel import (
    PRE_RELEASE_STANDARD_PICTURE,
    SAMPLE_WATERMARK_PICTURE,
    google_withhold_reason,
)
from .shopify_seo_resync import CANDIDATES_SQL, DESCRIPTION, LISTING, SEO, group_products, resync_seo_text

log = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/v1/shopify",
    tags=["shopify-one-off-jobs"],
    dependencies=[Depends(require_platform_admin_request)],
)

SEO_CONFIRMATION = "RESYNC_SEO_TEXT"
LISTING_CONFIRMATIONS = {LISTING: "RESYNC_LISTING_TEXT", DESCRIPTION: "RESYNC_LISTING_DESCRIPTION"}
IMAGES_CONFIRMATION = "ENLARGE_SMALL_IMAGES"
SEO_MAX_PER_CALL = 50
LISTING_MAX_PER_CALL = 25  # each write also renames the address
COPY_GROUPS_MAX_PER_CALL = 20
IMAGES_MAX_PER_CALL = 10
IMAGES_REPORT_PAGE = 200  # products per report page; follow next_after for the rest
# No new product is started after this many seconds. One SEO product already
# started takes a few seconds (retry waits never cross the budget); one picture
# step already started (upload + Shopify processing wait, or swap + read-back)
# can take up to ~20 s, hence the smaller budget.
SEO_TIME_BUDGET_SECONDS = 45.0
IMAGES_TIME_BUDGET_SECONDS = 35.0

ProductGid = Annotated[str, StringConstraints(pattern=r"^gid://shopify/Product/[0-9]{1,20}$")]

AUDIT_SQL = """insert into tcg.marketplace_audit_events(
   owner_id,actor_user_id,action,entity_type,entity_id,old_values,new_values,notes)
 values($1,$2,$3,'LISTING',$4,$5::jsonb,$6::jsonb,$7)"""

# Seams for tests.
clock = time.monotonic
sleep = asyncio.sleep


def shopify_client_for(settings: Any) -> ShopifyAdminClient:
    if not (settings.shopify_shop_domain and settings.shopify_client_id and settings.shopify_client_secret):
        raise HTTPException(status_code=503, detail="Shopify is not configured on this server")
    return ShopifyAdminClient(shop_domain=settings.shopify_shop_domain, client_id=settings.shopify_client_id,
                              client_secret=settings.shopify_client_secret,
                              api_version=settings.shopify_api_version)


def _request_id(request: Request, job: str) -> str:
    return getattr(request.state, "request_id", None) or f"{job}:{uuid4()}"


def _unique(values: list[str]) -> list[str]:
    return list(dict.fromkeys(values))


async def _insert_audit(connection: Any, *, owner_id: Any, actor: UUID, action: str, link_id: Any,
                        old: Mapping[str, Any], new: Mapping[str, Any], notes: str) -> None:
    await connection.execute(AUDIT_SQL, owner_id, actor, action, link_id,
                             json.dumps(jsonable_encoder(old)), json.dumps(jsonable_encoder(new)), notes)


# --- SEO text re-sync ---------------------------------------------------------

async def _seo_products(request: Request, user: AuthenticatedUser, request_id: str,
                        scope: str = SEO) -> list[dict[str, Any]]:
    async with user_connection(request.app.state.db_pool, user.user_id, request_id,
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        rows = [dict(row) for row in await connection.fetch(CANDIDATES_SQL)]
    return sorted(group_products(rows, scope=scope), key=lambda product: product["product_gid"])


def _not_reached_tail(results: list[dict[str, Any]], after: str | None) -> tuple[int, str | None]:
    """How many products were not looked at, and where the next report should start."""
    first = next((i for i, row in enumerate(results) if row["status"] == "NOT_REACHED"), None)
    if first is None:
        return 0, None
    return len(results) - first, (results[first - 1]["product_gid"] if first else after)


def _seo_row(row: Mapping[str, Any]) -> dict[str, Any]:
    keep = ("product_gid", "inventory_codes", "pooled", "status", "reason", "before", "after", "fields",
            "read_back", "facts_change", "retryable", "status_code", "write_sent", "audit_recorded")
    return {key: row[key] for key in keep if key in row}


async def _resync_report(request: Request, user: AuthenticatedUser, *, limit: int, after: str | None,
                         scope: str) -> dict:
    request_id = _request_id(request, f"shopify-{scope}-resync-report")
    products = await _seo_products(request, user, request_id, scope)
    if after:
        products = [product for product in products if product["product_gid"] > after]
    client = shopify_client_for(get_settings())
    async with client.session():
        report = await resync_seo_text(products, client=client, apply=False, limit=limit,
                                       deadline=clock() + SEO_TIME_BUDGET_SECONDS, clock=clock, sleep=sleep,
                                       scope=scope)
    results = report["results"]
    remaining, resume_after = _not_reached_tail(results, after)
    would = [_seo_row(row) for row in results if row["status"] == "WOULD_UPDATE"]
    return jsonable_encoder({
        "mode": "DRY_RUN",
        "scope": scope,
        "products_considered": report["products_considered"],
        "counts": report["counts"],
        "stopped": report["stopped"],
        "time_budget_reached": report["time_budget_reached"],
        "would_change": would,
        "product_ids_to_apply": [row["product_gid"] for row in would],
        "problems": [_seo_row(row) for row in results if row["status"] in {"SKIPPED", "ERROR"}],
        "products_not_checked": remaining,
        "resume_after": resume_after,
    })


@router.get("/seo-resync/report")
async def seo_resync_report(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    limit: int = Query(default=20, ge=1, le=SEO_MAX_PER_CALL),
    after: str | None = Query(default=None, max_length=200),
) -> dict:
    """Dry run: which live products would get new SEO text, before and after. Writes nothing."""

    return await _resync_report(request, user, limit=limit, after=after, scope=SEO)


@router.get("/listing-resync/report")
async def listing_resync_report(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    limit: int = Query(default=20, ge=1, le=SEO_MAX_PER_CALL),
    after: str | None = Query(default=None, max_length=200),
    scope: Literal["listing", "description"] = Query(default=LISTING),
) -> dict:
    """Plan 30 dry run: new heading, description, SEO text, address and Google condition. Writes nothing.

    ``scope=description``: the description only, with the closing text before and after.
    """

    return await _resync_report(request, user, limit=limit, after=after, scope=scope)


class SeoResyncApply(BaseModel):
    confirm: Literal["RESYNC_SEO_TEXT"]
    product_ids: list[ProductGid] = Field(min_length=1, max_length=SEO_MAX_PER_CALL)


async def _resync_apply(request: Request, user: AuthenticatedUser, wanted_ids: list[str], *, scope: str) -> dict:
    request_id = _request_id(request, f"shopify-{scope}-resync-apply")
    wanted = _unique(wanted_ids)
    products = await _seo_products(request, user, request_id, scope)
    known = {product["product_gid"] for product in products}
    unknown = [gid for gid in wanted if gid not in known]
    if unknown:
        raise HTTPException(status_code=422, detail={
            "message": "These are not published Drop Rate Shopify listings; nothing was changed.",
            "product_ids": unknown})
    listing = scope == LISTING
    action_stem, notes = {
        LISTING: ("SHOPIFY_LISTING_TEXT",
                  "Title, description, SEO text, address (old address redirected) and Google condition "
                  "(founder route, Plan 30 listing re-sync)."),
        DESCRIPTION: ("SHOPIFY_LISTING_DESCRIPTION",
                      "Product description only (founder route, listing re-sync, scope description)."),
        SEO: ("SHOPIFY_SEO_TEXT", "SEO title/description only (founder route, shopify_seo_resync)."),
    }[scope]
    done_action, unverified_action = f"{action_stem}_RESYNCED", f"{action_stem}_RESYNC_UNVERIFIED"
    field = scope

    async def on_written(product: Mapping[str, Any], result: dict[str, Any]) -> None:
        action = done_action if result["status"] == "UPDATED" else unverified_action
        try:
            async with user_connection(request.app.state.db_pool, user.user_id, request_id) as connection:
                await require_platform_admin(connection)
                for link in product["links"]:
                    await _insert_audit(
                        connection, owner_id=link["owner_id"], actor=user.user_id, action=action,
                        link_id=link["link_id"],
                        old={"shopify_product_gid": product["product_gid"], "inventory_id": link["inventory_id"],
                             field: result.get("before")},
                        new={field: result.get("after"), "status": result["status"],
                             "reason": result.get("reason"), "fields": result.get("fields"),
                             "read_back": result.get("read_back")},
                        notes=notes)
            result["audit_recorded"] = True
        except Exception as exc:  # noqa: BLE001 - Shopify already changed; report it, never hide it
            log.error("SHOPIFY_%s_RESYNC_AUDIT_FAILED product=%s type=%s", field.upper(),
                      product["product_gid"], type(exc).__name__)
            result["audit_recorded"] = False

    client = shopify_client_for(get_settings())
    async with client.session():
        report = await resync_seo_text(products, client=client, apply=True, only_product_gids=wanted,
                                       deadline=clock() + SEO_TIME_BUDGET_SECONDS, clock=clock, sleep=sleep,
                                       on_written=on_written, scope=scope)
    results = report["results"]
    finished = {row["product_gid"] for row in results if row["status"] != "NOT_REACHED"}
    response: dict[str, Any] = {
        "mode": "APPLY",
        "scope": scope,
        "counts": report["counts"],
        "stopped": report["stopped"],
        "time_budget_reached": report["time_budget_reached"],
        "products": [_seo_row(row) for row in results if row["status"] != "NOT_REACHED"],
        "remaining_product_ids": [gid for gid in wanted if gid not in finished],
    }
    if listing:
        # The theme finds sibling copies by address (drop_rate.copy_handles);
        # these catalogue groups need /copy-groups/refresh after the rename.
        by_gid = {product["product_gid"]: product for product in products}
        response["copy_group_catalogue_ids"] = sorted({
            catalogue_id
            for row in results if row["status"] == "UPDATED"
            for catalogue_id in by_gid[row["product_gid"]].get("catalogue_ids", [])
        })
    return jsonable_encoder(response)


@router.post("/seo-resync/apply")
async def seo_resync_apply(
    payload: SeoResyncApply,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    """Write the new SEO title and description to exactly the named products, then read each back."""

    return await _resync_apply(request, user, payload.product_ids, scope=SEO)


class ListingResyncApply(BaseModel):
    scope: Literal["listing", "description"] = LISTING
    confirm: Literal["RESYNC_LISTING_TEXT", "RESYNC_LISTING_DESCRIPTION"]
    product_ids: list[ProductGid] = Field(min_length=1, max_length=LISTING_MAX_PER_CALL)

    @model_validator(mode="after")
    def confirm_names_the_scope(self) -> "ListingResyncApply":
        if self.confirm != LISTING_CONFIRMATIONS[self.scope]:
            raise ValueError("confirm does not match scope")
        return self


@router.post("/listing-resync/apply")
async def listing_resync_apply(
    payload: ListingResyncApply,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    """Plan 30: write heading, description, SEO text, readable address and Google condition, read each back.

    ``scope: "description"`` writes the description only.
    """

    return await _resync_apply(request, user, payload.product_ids, scope=payload.scope)


class CopyGroupRefresh(BaseModel):
    confirm: Literal["REFRESH_COPY_GROUPS"]
    catalogue_ids: list[UUID] = Field(min_length=1, max_length=COPY_GROUPS_MAX_PER_CALL)


@router.post("/copy-groups/refresh")
async def copy_groups_refresh(
    payload: CopyGroupRefresh,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    """Rewrite drop_rate.copy_handles for the named catalogue cards from their live addresses."""

    request_id = _request_id(request, "shopify-copy-groups-refresh")
    deadline = clock() + SEO_TIME_BUDGET_SECONDS
    results: list[dict[str, Any]] = []
    client = shopify_client_for(get_settings())
    async with client.session():
        async with user_connection(request.app.state.db_pool, user.user_id, request_id,
                                   readonly_snapshot=True) as connection:
            await require_platform_admin(connection)
            for catalogue_id in dict.fromkeys(payload.catalogue_ids):
                if clock() >= deadline:
                    results.append({"catalogue_id": str(catalogue_id), "status": "NOT_REACHED"})
                    continue
                try:
                    results.append(await sync_shopify_copy_group_metadata(
                        connection, client, catalogue_id=catalogue_id))
                except ShopifyApiError as exc:
                    log.warning("SHOPIFY_COPY_GROUP_REFRESH_ERROR catalogue=%s retryable=%s",
                                catalogue_id, exc.retryable)
                    results.append({"catalogue_id": str(catalogue_id), "status": "ERROR",
                                    "retryable": bool(exc.retryable)})
    counts: dict[str, int] = {}
    for row in results:
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    return jsonable_encoder({"counts": counts, "results": results})


# --- Small listing pictures ---------------------------------------------------

def _connect(request: Request, user: AuthenticatedUser, request_id: str):
    @asynccontextmanager
    async def connect():
        async with user_connection(request.app.state.db_pool, user.user_id, request_id) as connection:
            await require_platform_admin(connection)
            yield connection

    return connect


@router.get("/small-images/report")
async def small_images_report(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    include_held: bool = Query(default=False),
    after: str | None = Query(default=None, max_length=200),
    limit: int = Query(default=IMAGES_REPORT_PAGE, ge=1, le=MAX_PRODUCTS),
) -> dict:
    """Dry run of the small-picture backfill, incl. eBay listings that probably show the old picture."""

    request_id = _request_id(request, "shopify-small-images-report")
    settings = get_settings()
    shopify = shopify_client_for(settings)
    async with shopify.session():
        report = await run_backfill(_connect(request, user, request_id), shopify, settings=settings,
                                    user_id=user.user_id, apply=False, include_held=include_held, after=after,
                                    limit=limit, deadline=clock() + IMAGES_TIME_BUDGET_SECONDS, clock=clock)
    report.pop("results", None)
    return jsonable_encoder(report)


class SmallImagesApply(BaseModel):
    confirm: Literal["ENLARGE_SMALL_IMAGES"]
    product_ids: list[ProductGid] = Field(min_length=1, max_length=IMAGES_MAX_PER_CALL)
    include_held: bool = False


def _image_audit(user: AuthenticatedUser):
    async def audit(connection: Any, outcome: Mapping[str, Any], members: list[dict]) -> None:
        if outcome.get("added"):    # a product that had no picture got its stock picture (15 Dec 2026)
            action = ("SHOPIFY_LISTING_IMAGE_ADDED" if outcome["status"] == "FIXED"
                      else "SHOPIFY_LISTING_IMAGE_ADD_FAILED")
        else:
            action = ("SHOPIFY_LISTING_IMAGE_ENLARGED" if outcome["status"] == "FIXED"
                      else "SHOPIFY_LISTING_IMAGE_ENLARGE_FAILED")
        for member in members:
            await _insert_audit(
                connection, owner_id=member["owner_id"], actor=user.user_id, action=action,
                link_id=member["link_id"],
                old={"shopify_product_gid": outcome["product_id"], "inventory_id": member["inventory_id"],
                     "media_id": outcome.get("old_media_id"), "size": outcome.get("size"),
                     "stock_picture_asset_id": outcome.get("asset_id")},
                new={"status": outcome["status"], "media_id": outcome.get("new_media_id"),
                     "size": outcome.get("new_size"), "google_channel": outcome.get("google_channel"),
                     "reason": outcome.get("reason")},
                notes="Main picture only (founder route, listing_image_backfill).")

    return audit


@router.post("/small-images/apply")
async def small_images_apply(
    payload: SmallImagesApply,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    """Enlarge the small main picture of exactly the named products, checked by read-back."""

    request_id = _request_id(request, "shopify-small-images-apply")
    wanted = _unique(payload.product_ids)
    settings = get_settings()
    shopify = shopify_client_for(settings)
    try:
        async with shopify.session():
            report = await run_backfill(_connect(request, user, request_id), shopify, settings=settings,
                                        user_id=user.user_id, apply=True, include_held=payload.include_held,
                                        product_ids=wanted, deadline=clock() + IMAGES_TIME_BUDGET_SECONDS,
                                        clock=clock, audit=_image_audit(user))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail={"message": f"{exc}; nothing was changed."}) from None
    done = {row["product_id"] for row in report["results"] if row["status"] != "NOT_REACHED"}
    report["remaining_product_ids"] = [gid for gid in wanted if gid not in done]
    return jsonable_encoder(report)



# --- Plan 30: SAMPLE-picture One Piece listings off the Google channel ---------
#
# Owner decision 13 Dec 2026. The same check new listings get at publication
# (shopify_google_channel.google_withhold_reason) applied to listings that are
# already live: only the Google & YouTube publication changes; the shop,
# eBay and Whatnot listings are untouched.

GOOGLE_SAMPLE_CONFIRMATION = "WITHHOLD_SAMPLE_PICTURES_FROM_GOOGLE"
GOOGLE_SAMPLE_MAX_PER_CALL = 50

GOOGLE_SAMPLE_CANDIDATES_SQL = """
select sil.shopify_product_gid,
       jsonb_agg(jsonb_build_object('link_id', sil.id, 'owner_id', sil.owner_id,
                                    'inventory_id', sil.inventory_id)) as links
from tcg.shopify_inventory_links sil
where sil.sync_state = 'PUBLISHED' and not sil.test_mode and sil.shopify_product_gid is not null
group by sil.shopify_product_gid
order by sil.shopify_product_gid
"""


async def _sample_products(request: Request, user: AuthenticatedUser, request_id: str) -> list[dict[str, Any]]:
    async with user_connection(request.app.state.db_pool, user.user_id, request_id,
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        rows = [dict(row) for row in await connection.fetch(GOOGLE_SAMPLE_CANDIDATES_SQL)]
        out = []
        for row in rows:
            links = row["links"]
            links = json.loads(links) if isinstance(links, (str, bytes)) else list(links or [])
            ids = [str(link["inventory_id"]) for link in links]
            reason = await google_withhold_reason(connection, ids)
            if reason in (SAMPLE_WATERMARK_PICTURE, PRE_RELEASE_STANDARD_PICTURE):
                out.append({"shopify_product_gid": row["shopify_product_gid"], "links": links,
                            "reason": reason})
    return out


def _google_publication() -> str:
    publication = get_settings().shopify_google_publication_gid
    if not publication:
        raise HTTPException(status_code=503, detail="The Google & YouTube publication is not configured")
    return publication


async def _on_google(client: ShopifyAdminClient, product_ids: list[str], publication: str) -> dict[str, bool]:
    states: dict[str, bool] = {}
    for start in range(0, len(product_ids), 50):
        chunk = product_ids[start:start + 50]
        data = await client.graphql(
            query="""
            query DropRateGooglePublished($ids: [ID!]!, $publication: ID!) {
              nodes(ids: $ids) { ... on Product { id publishedOnPublication(publicationId: $publication) } }
            }
            """,
            variables={"ids": chunk, "publication": publication},
        )
        for node in (data.get("nodes") or []):
            if isinstance(node, dict) and node.get("id"):
                states[str(node["id"])] = bool(node.get("publishedOnPublication"))
    return states


@router.get("/google-sample/report")
async def google_sample_report(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    """Dry run: live listings whose picture carries Bandai's SAMPLE mark, and how many are on Google now."""

    request_id = _request_id(request, "shopify-google-sample-report")
    products = await _sample_products(request, user, request_id)
    publication = _google_publication()
    client = shopify_client_for(get_settings())
    async with client.session():
        states = await _on_google(client, [row["shopify_product_gid"] for row in products], publication)
    on_google = [row["shopify_product_gid"] for row in products if states.get(row["shopify_product_gid"])]
    return jsonable_encoder({
        "mode": "DRY_RUN",
        "reason": SAMPLE_WATERMARK_PICTURE,
        "reasons": {r: sum(1 for p in products if p.get("reason") == r)
                    for r in (SAMPLE_WATERMARK_PICTURE, PRE_RELEASE_STANDARD_PICTURE)},
        "sample_picture_listings": len(products),
        "on_google_now": len(on_google),
        "product_ids_to_apply": on_google,
    })


class GoogleSampleApply(BaseModel):
    confirm: Literal["WITHHOLD_SAMPLE_PICTURES_FROM_GOOGLE"]
    product_ids: list[ProductGid] = Field(min_length=1, max_length=GOOGLE_SAMPLE_MAX_PER_CALL)


@router.post("/google-sample/apply")
async def google_sample_apply(
    payload: GoogleSampleApply,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    """Take exactly the named SAMPLE-picture listings off the Google channel; read each back; audit."""

    request_id = _request_id(request, "shopify-google-sample-apply")
    wanted = _unique(payload.product_ids)
    products = {row["shopify_product_gid"]: row for row in await _sample_products(request, user, request_id)}
    unknown = [gid for gid in wanted if gid not in products]
    if unknown:
        raise HTTPException(status_code=422, detail={
            "message": "These are not live listings with a SAMPLE picture; nothing was changed.",
            "product_ids": unknown})
    publication = _google_publication()
    deadline = clock() + SEO_TIME_BUDGET_SECONDS
    results: list[dict[str, Any]] = []
    client = shopify_client_for(get_settings())
    async with client.session():
        for gid in wanted:
            if clock() >= deadline:
                results.append({"product_gid": gid, "status": "NOT_REACHED"})
                continue
            try:
                await client.unpublish_product(product_id=gid, publication_id=publication)
                still = await client.product_published_on_publication(product_id=gid, publication_id=publication)
                status = "WITHHELD" if not still else "STILL_ON_GOOGLE"
            except ShopifyApiError as exc:
                log.warning("SHOPIFY_GOOGLE_SAMPLE_ERROR product=%s retryable=%s", gid, exc.retryable)
                status = "ERROR"
            row = products[gid]
            try:
                async with user_connection(request.app.state.db_pool, user.user_id, request_id) as connection:
                    await require_platform_admin(connection)
                    for link in row["links"]:
                        await _insert_audit(
                            connection, owner_id=link["owner_id"], actor=user.user_id,
                            action="SHOPIFY_GOOGLE_CHANNEL_WITHHELD", link_id=link["link_id"],
                            old={"shopify_product_gid": gid, "inventory_id": link["inventory_id"], "google": True},
                            new={"google": status != "WITHHELD", "status": status,
                                 "reason": row.get("reason", SAMPLE_WATERMARK_PICTURE)},
                            notes="Google & YouTube channel only (Plan 30/31, owner decisions 13 Dec 2026).")
                audit = True
            except Exception as exc:  # noqa: BLE001 - Shopify already changed; report it, never hide it
                log.error("SHOPIFY_GOOGLE_SAMPLE_AUDIT_FAILED product=%s type=%s", gid, type(exc).__name__)
                audit = False
            results.append({"product_gid": gid, "status": status, "audit_recorded": audit})
            await sleep(0.3)
    counts: dict[str, int] = {}
    for row in results:
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    return jsonable_encoder({
        "mode": "APPLY", "counts": counts, "results": results,
        "remaining_product_ids": [row["product_gid"] for row in results if row["status"] == "NOT_REACHED"],
    })



# --- Plan 30 part 2: card and set pages ----------------------------------------
#
# The nightly job (card_pages.run_loop, TCG_CARD_PAGES_ENABLED) does this every
# night; these routes let a founder see the batch first and start a pass now.

CARD_PAGES_CONFIRMATION = "WRITE_CARD_PAGES"
card_pages_state: dict[str, Any] = {"running": False, "last": None}


@router.get("/card-pages/report")
async def card_pages_report(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    """Dry run: how many set and card pages the batch makes, priced and in stock. Writes nothing."""
    from . import card_pages
    request_id = _request_id(request, "card-pages-report")
    async with user_connection(request.app.state.db_pool, user.user_id, request_id,
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
    report = await card_pages.run_pass(request.app.state.db_pool, None, user.user_id, apply=False)
    state = {key: value for key, value in card_pages_state.items() if key != "task"}
    return jsonable_encoder({**report, "enabled": card_pages.enabled(), "state": state})


class CardPagesRun(BaseModel):
    confirm: Literal["WRITE_CARD_PAGES"]
    limit: int | None = Field(default=None, ge=1, le=10000)
    # Pages made for the first time in this pass (default: TCG_CARD_PAGES_NEW_PER_PASS).
    new_pages: int | None = Field(default=None, ge=0, le=5000)


@router.post("/card-pages/run")
async def card_pages_run(
    payload: CardPagesRun,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    """Start one pass now, in the background (a full pass takes about an hour). Never deletes."""
    from . import card_pages
    request_id = _request_id(request, "card-pages-run")
    async with user_connection(request.app.state.db_pool, user.user_id, request_id) as connection:
        await require_platform_admin(connection)
    if card_pages_state["running"]:
        raise HTTPException(status_code=409, detail="A card pages pass is already running")
    client = shopify_client_for(get_settings())
    pool, actor = request.app.state.db_pool, user.user_id

    async def run() -> None:
        card_pages_state["running"] = True
        try:
            async with client.session():
                card_pages_state["last"] = await card_pages.run_pass(pool, client, actor, apply=True,
                                                                     limit=payload.limit,
                                                                     new_pages=payload.new_pages)
        except Exception as exc:  # noqa: BLE001 - reported through the status route
            card_pages_state["last"] = {"mode": "APPLY", "error": type(exc).__name__, "detail": str(exc)[:300]}
            log.error("CARD_PAGES_RUN_FAILED type=%s", type(exc).__name__)
        finally:
            card_pages_state["running"] = False

    card_pages_state["task"] = asyncio.create_task(run())
    return {"status": "STARTED", "limit": payload.limit, "new_pages": payload.new_pages}
