"""Founder-run, one-off Shopify jobs exposed as signed-in admin routes.

Two merged jobs need production's database and Shopify credentials, which only
the Railway service has, so they could not be run from a laptop. These routes
run the same module code the command-line scripts run, one deliberate step at a
time (dry run, a small first apply, then the rest), from the signed-in web app:

* SEO text re-sync (``shopify_seo_resync``; script
  ``backend/scripts/resync_shopify_seo_text.py``): SEO title/description only.
* Small listing pictures (``listing_image_backfill``; script
  ``backend/scripts/fix_small_listing_images.py``): enlarge the main picture of
  live listings under Google's 500x500 minimum.

Rules (same as the eBay fee backfill in ``ebay_fees``):

* platform admin only (``require_platform_admin_request``);
* the report routes write nothing, anywhere (read-only database snapshot; the
  module's dry run never writes to Shopify);
* the apply routes need an exact ``confirm`` word and a short list of named
  Shopify products, and touch only those products;
* every request is time-bounded: no new product is started after
  ``REQUEST_BUDGET_SECONDS``; the rest are reported NOT_REACHED so the founder
  calls again rather than the request timing out;
* each apply writes an audit row before anything changes (so an audit failure
  stops the run with nothing touched) and one after with the outcome;
* nothing is scheduled; title, handle, price, stock and publication are never
  changed (the modules enforce and read back this).

See docs/SHOPIFY_OPS_ROUTES.md for the exact calls in order.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field, field_validator

from . import listing_image_backfill as image_backfill
from . import shopify_seo_resync as seo_resync
from .access_control import require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .settings import get_settings
from .shopify_client import ShopifyAdminClient

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/v1/shopify",
    tags=["shopify-ops"],
    dependencies=[Depends(require_platform_admin_request)],
)

# No new product is started after this many seconds; a product already started
# is finished and read back, so a request ends at roughly a minute at worst.
REQUEST_BUDGET_SECONDS = 40.0
SEO_APPLY_MAX = 50
IMAGES_APPLY_MAX = 10
SEO_REPORT_MAX = 100
PRODUCT_GID_PATTERN = r"^gid://shopify/Product/[0-9]{1,20}$"
AUDIT_ENTITY = "SHOPIFY_OPS_RUN"

AUDIT_SQL = """insert into tcg.audit_events(actor,request_id,action,entity_type,entity_id,old_values,new_values)
values ($1,$2,$3,$4,$5,null,$6::jsonb)"""

clock = time.monotonic
sleep = asyncio.sleep


def _client() -> ShopifyAdminClient:
    settings = get_settings()
    if not (settings.shopify_shop_domain and settings.shopify_client_id and settings.shopify_client_secret):
        raise HTTPException(status_code=409, detail="Shopify is not configured")
    return ShopifyAdminClient(
        shop_domain=settings.shopify_shop_domain,
        client_id=settings.shopify_client_id,
        client_secret=settings.shopify_client_secret,
        api_version=settings.shopify_api_version,
    )


def _deadline() -> float:
    return clock() + REQUEST_BUDGET_SECONDS


class _ProductList(BaseModel):
    @field_validator("product_ids", check_fields=False)
    @classmethod
    def _unique(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("product_ids must not repeat")
        return value


class SeoResyncApply(_ProductList):
    confirm: Literal["RESYNC_SEO_TEXT"]
    product_ids: list[Annotated[str, Field(pattern=PRODUCT_GID_PATTERN)]] = Field(
        min_length=1, max_length=SEO_APPLY_MAX)


class SmallImagesApply(_ProductList):
    confirm: Literal["ENLARGE_SMALL_IMAGES"]
    product_ids: list[Annotated[str, Field(pattern=PRODUCT_GID_PATTERN)]] = Field(
        min_length=1, max_length=IMAGES_APPLY_MAX)
    include_held: bool = False


async def _audit(request: Request, user_id: UUID, *, action: str, run_id: UUID, values: dict) -> None:
    async with user_connection(request.app.state.db_pool, user_id, request.state.request_id) as connection:
        await connection.execute(
            AUDIT_SQL, str(user_id), str(request.state.request_id), action, AUDIT_ENTITY, run_id,
            json.dumps(jsonable_encoder(values)))


# --- SEO text re-sync --------------------------------------------------------

async def _seo_products(request: Request, user_id: UUID) -> list[dict[str, Any]]:
    """Every published product, grouped exactly as the script does, sorted by id."""

    async with user_connection(request.app.state.db_pool, user_id, request.state.request_id,
                               readonly_snapshot=True) as connection:
        rows = [dict(row) for row in await connection.fetch(seo_resync.CANDIDATES_SQL)]
    return sorted(seo_resync.group_products(rows), key=lambda product: product["product_gid"])


def _seo_view(report: dict[str, Any], products: list[dict[str, Any]], after: str | None = None) -> dict[str, Any]:
    results = report["results"]
    not_reached = [row["product_gid"] for row in results if row["status"] == "NOT_REACHED"]
    # Results follow the sorted page; carry on from just before the first product
    # not reached (a blocked product after it is reported SKIPPED without any call).
    first = next((index for index, row in enumerate(results) if row["status"] == "NOT_REACHED"), None)
    next_after = None if first is None else (results[first - 1]["product_gid"] if first else after)
    return {
        **report,
        "would_change_product_ids": [r["product_gid"] for r in results if r["status"] == "WOULD_UPDATE"],
        "changed_product_ids": [r["product_gid"] for r in results if r["status"] == "UPDATED"],
        "not_reached_product_ids": not_reached,
        "remaining": len(not_reached),
        # Pass as ``after`` to carry on from here (report only).
        "next_after": next_after,
        "published_products": len(products),
    }


@router.get("/seo-resync/report")
async def shopify_seo_resync_report(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    limit: int = Query(default=25, ge=1, le=SEO_REPORT_MAX),
    after: str | None = Query(default=None, pattern=PRODUCT_GID_PATTERN),
) -> dict:
    """Dry run: which live products would get new SEO text, before and after. Writes nothing."""

    products = await _seo_products(request, user.user_id)
    page = [product for product in products if after is None or product["product_gid"] > after]
    client = _client()
    async with client.session():
        report = await seo_resync.resync_seo_text(
            page, client=client, apply=False, limit=limit, deadline=_deadline(), clock=clock, sleep=sleep)
    return jsonable_encoder(_seo_view(report, products, after))


@router.post("/seo-resync/apply")
async def shopify_seo_resync_apply(
    payload: SeoResyncApply,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    """Rewrite the SEO title/description of the named products only. Run the report first."""

    products = await _seo_products(request, user.user_id)
    by_gid = {product["product_gid"]: product for product in products}
    unknown = [gid for gid in payload.product_ids if gid not in by_gid]
    if unknown:
        raise HTTPException(status_code=422, detail={
            "error": "NOT_PUBLISHED_DROP_RATE_PRODUCTS", "product_ids": unknown,
            "message": "Nothing was changed. Use product ids from the report."})
    named = set(payload.product_ids)
    selected = [product for product in products if product["product_gid"] in named]
    client = _client()
    run_id = uuid4()
    await _audit(request, user.user_id, action="SHOPIFY_SEO_RESYNC_REQUESTED", run_id=run_id,
                 values={"product_ids": payload.product_ids})
    async with client.session():
        report = await seo_resync.resync_seo_text(
            selected, client=client, apply=True, deadline=_deadline(), clock=clock, sleep=sleep)
    view = _seo_view(report, products)
    view.pop("next_after")
    await _audit(request, user.user_id, action="SHOPIFY_SEO_RESYNC_APPLIED", run_id=run_id, values={
        "counts": report["counts"], "stopped": report["stopped"],
        "changed": [{key: row.get(key) for key in ("product_gid", "before", "after")}
                    for row in report["results"] if row["status"] in {"UPDATED", "MISMATCH"}],
        "results": [{key: row.get(key) for key in ("product_gid", "status", "reason", "fields")}
                    for row in report["results"]],
    })
    logger.info("SHOPIFY_SEO_RESYNC_APPLY run=%s counts=%s stopped=%s", run_id, report["counts"], report["stopped"])
    return jsonable_encoder({**view, "audit_run_id": run_id})


# --- Small listing pictures --------------------------------------------------

def _image_connect(request: Request, user_id: UUID, *, readonly: bool):
    @asynccontextmanager
    async def connect():
        async with user_connection(request.app.state.db_pool, user_id, request.state.request_id,
                                   readonly_snapshot=readonly) as connection:
            await require_platform_admin(connection)  # as the script does, per transaction
            yield connection

    return connect


@router.get("/small-images/report")
async def shopify_small_images_report(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    after: str | None = Query(default=None, pattern=PRODUCT_GID_PATTERN),
    include_held: bool = False,
) -> dict:
    """Dry run of the small-picture fix, with live eBay listings that probably show the old picture.

    Writes nothing: read-only database snapshot, Shopify reads only.
    """

    client = _client()
    async with client.session():
        report = await image_backfill.run_backfill(
            _image_connect(request, user.user_id, readonly=True), client, settings=get_settings(),
            apply=False, include_held=include_held, after=after, deadline=_deadline(), clock=clock)
    report["remaining"] = len(report["not_reached_product_ids"])
    return jsonable_encoder(report)


@router.post("/small-images/apply")
async def shopify_small_images_apply(
    payload: SmallImagesApply,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    """Enlarge the main picture of the named products only. Run the report first."""

    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id,
                               readonly_snapshot=True) as connection:
        live = {str(row["product_id"]) for row in await connection.fetch(
            image_backfill.LIVE_SQL, image_backfill.MAX_PRODUCTS)}
    unknown = [gid for gid in payload.product_ids if gid not in live]
    if unknown:
        raise HTTPException(status_code=422, detail={
            "error": "NOT_LIVE_DROP_RATE_PRODUCTS", "product_ids": unknown,
            "message": "Nothing was changed. Use product ids from the report."})
    client = _client()
    run_id = uuid4()
    await _audit(request, user.user_id, action="SHOPIFY_SMALL_IMAGES_REQUESTED", run_id=run_id,
                 values={"product_ids": payload.product_ids, "include_held": payload.include_held})
    async with client.session():
        report = await image_backfill.run_backfill(
            _image_connect(request, user.user_id, readonly=False), client, settings=get_settings(),
            user_id=user.user_id, apply=True, include_held=payload.include_held,
            product_ids=payload.product_ids, deadline=_deadline(), clock=clock)
    report["remaining"] = len(report["not_reached_product_ids"])
    await _audit(request, user.user_id, action="SHOPIFY_SMALL_IMAGES_APPLIED", run_id=run_id, values={
        "counts": report["counts"], "changed_product_ids": report["changed_product_ids"],
        "not_reached_product_ids": report["not_reached_product_ids"],
        "include_held": payload.include_held,
    })
    logger.info("SHOPIFY_SMALL_IMAGES_APPLY run=%s counts=%s", run_id, report["counts"])
    return jsonable_encoder({**report, "audit_run_id": run_id})
