"""Make the Shopify-synced Whatnot listings buy-it-now (founder tool, 6 Dec 2026).

The Shopify Whatnot app put our ~490 Shopify products on Whatnot as inactive Auctions with "Reserve
for Live" on. Seller Hub offers no bulk change for them (select-all gives only Add to Show, Duplicate
and Delete), so each would need about five clicks. Whatnot's Seller API does it in one call per
product:

    POST /merchandising/products/{id} {"transaction_type": "buy_it_now", "reserve_for_live": false}

The price is not sent, so the variant keeps its price (Whatnot: "It is the buy-it-now price, or the
auction start price when the product is sold at auction").

NOT ACTIVATION (6 Dec 2026, found in production): after this call the Shopify-synced listings stay on
Seller Hub's Inactive tab, as Buy It Now. Whatnot's published Seller API has no activate call and no
active/inactive field (checked against openapi.json), so this tool cannot activate them or see
whether they are active. Each must be activated in Seller Hub. The result says BUY_IT_NOW_SET, never
"live".

Which products: a Whatnot product is changed only when
* it has exactly one variant whose SKU is one of ours that is live for sale on Shopify now
  (PUBLISHED link, APPROVED, FOR_SALE), so Whatnot-only listings ("DR-" SKUs) are never touched;
* its format is Auction. The duplicates created on Whatnot by hand with our SKUs were buy-it-now
  (deactivated on 4 Dec) and stay as they are;
* the variant has a price and at least one in stock.
A SKU found on two Auction products, or already on a live buy-it-now product, is held back.

Founder only, under /api/v1/founder/whatnot/synced-buy-it-now:
    GET  /scan?cursor=   one page of Whatnot products (50), each judged; read only.
    POST /apply          {"confirm": "MAKE_BUY_IT_NOW", "product_ids": [...] (at most 25)}: each is
                         checked again, changed, and read back; the first refusal stops the batch.
Needs TCG_WHATNOT_API_TOKEN with read and write merchandising scopes.
"""
from __future__ import annotations

import logging
from typing import Annotated, Any, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from .access_control import require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .settings import get_settings
from .whatnot_client import NOT_CONFIGURED, WhatnotApiError, whatnot_client, whatnot_id

log = logging.getLogger(__name__)

CONFIRMATION = "MAKE_BUY_IT_NOW"
MAX_APPLY = 25
LIVE_SKUS_SQL = """select distinct l.sku from tcg.shopify_inventory_links l
join tcg.inventory_items i on i.id=l.inventory_id
where not l.test_mode and l.sync_state='PUBLISHED' and i.status='APPROVED' and i.sale_intent='FOR_SALE'
  and coalesce(btrim(l.sku),'')<>''"""

READY = "READY"
ALREADY_BUY_IT_NOW = "ALREADY_BUY_IT_NOW"
NOT_OURS = "NOT_A_LIVE_SHOPIFY_SKU"


def _price(variant: dict[str, Any]) -> str | None:
    price = variant.get("price")
    amount = str((price or {}).get("amount") or "").strip() if isinstance(price, dict) else ""
    return f"{amount} {str(price.get('currency') or '').upper()}".strip() if amount else None


def _stock(variant: dict[str, Any]) -> int:
    inventory = variant.get("inventory") if isinstance(variant.get("inventory"), dict) else {}
    try:
        return int(inventory.get("available_quantity") or 0)
    except (TypeError, ValueError):
        return 0


def judge(variants: list[dict[str, Any]], merchandising: dict[str, Any] | None, live_skus: set[str]) -> dict:
    """One Whatnot product's state, from its variants and merchandising. Pure."""
    skus = [str(v.get("sku") or "").strip() for v in variants]
    if len(variants) != 1 or skus[0] not in live_skus:
        return {"state": NOT_OURS, "sku": skus[0] if len(skus) == 1 else None}
    variant = variants[0]
    row = {"sku": skus[0], "price": _price(variant), "stock": _stock(variant)}
    if merchandising is None:
        return {**row, "state": "MERCHANDISING_UNREAD"}
    kind = str(merchandising.get("transaction_type") or "").lower()
    reserved = merchandising.get("reserved_for_live") is True
    row.update(format=kind or None, reserved_for_live=reserved)
    if kind == "buy_it_now" and not reserved:
        return {**row, "state": ALREADY_BUY_IT_NOW}
    if kind != "auction":
        return {**row, "state": "NOT_AN_AUCTION"}
    if not row["price"]:
        return {**row, "state": "NO_PRICE"}
    if row["stock"] < 1:
        return {**row, "state": "NO_STOCK"}
    return {**row, "state": READY}


async def _live_skus(request: Request, user: AuthenticatedUser) -> set[str]:
    request_id = getattr(request.state, "request_id", None) or f"whatnot-bin:{uuid4()}"
    async with user_connection(request.app.state.db_pool, user.user_id, request_id,
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        return {str(r["sku"]).strip() for r in await connection.fetch(LIVE_SKUS_SQL)}


def _client():
    try:
        return whatnot_client(get_settings())
    except WhatnotApiError as exc:
        if exc.reason == NOT_CONFIGURED:
            raise HTTPException(503, "The Whatnot API token (TCG_WHATNOT_API_TOKEN) is not set on the server.") from exc
        raise


def _failure(exc: WhatnotApiError) -> dict[str, Any]:
    return {"reason": exc.reason, "status_code": exc.status_code, "problem_type": exc.problem_type,
            "detail": exc.detail, "request_id": exc.request_id}


async def _product_state(client: Any, product_id: str, live_skus: set[str]) -> dict[str, Any]:
    variants = await client.list_variants(product_id)
    skus = [str(v.get("sku") or "").strip() for v in variants]
    merchandising = (await client.get_merchandising(product_id)
                     if len(variants) == 1 and skus[0] in live_skus else None)
    return judge(variants, merchandising, live_skus)


router = APIRouter(prefix="/api/v1/founder/whatnot/synced-buy-it-now", tags=["whatnot"],
                   dependencies=[Depends(require_platform_admin_request)])


@router.get("/scan")
async def scan(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)],
               cursor: str | None = Query(default=None, max_length=2048)) -> dict:
    """Read only: one page of Whatnot products, each judged. The page calls it until next_cursor is null."""
    live = await _live_skus(request, user)
    client = _client()
    try:
        page = await client.list_products_page(cursor=cursor)
        rows = []
        for product in page["data"]:
            product_id = whatnot_id(product.get("id"), "product id")
            state = await _product_state(client, product_id, live)
            if state["state"] == NOT_OURS:
                rows.append({"product_id": product_id, "state": NOT_OURS})
                continue
            rows.append({"product_id": product_id, "title": str(product.get("title") or "")[:200],
                         "url": product.get("url"), **state})
    except WhatnotApiError as exc:
        log.warning("WHATNOT_BIN_SCAN_FAILED reason=%s status=%s", exc.reason, exc.status_code)
        return {"mode": "READ_ONLY", "error": _failure(exc), "rows": [], "next_cursor": None}
    return {"mode": "READ_ONLY", "rows": rows, "next_cursor": page["next_cursor"],
            "live_shopify_skus": len(live)}


class ApplyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: Literal["MAKE_BUY_IT_NOW"]
    product_ids: list[str] = Field(min_length=1, max_length=MAX_APPLY)


@router.post("/apply")
async def apply(payload: ApplyRequest, request: Request,
                user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Each product: checked again, made buy-it-now with reserve-for-live off, read back. Stops at the first refusal."""
    live = await _live_skus(request, user)
    client = _client()
    results: list[dict[str, Any]] = []
    for raw in payload.product_ids:
        try:
            product_id = whatnot_id(raw, "product id")
        except WhatnotApiError:
            raise HTTPException(422, "A product id is not a Whatnot product id.") from None
        try:
            before = await _product_state(client, product_id, live)
            if before["state"] != READY:
                results.append({"product_id": product_id, "status": "SKIPPED", "reason": before["state"],
                                "sku": before.get("sku")})
                continue
            await client.sell_on_profile_shop(product_id)
            after = await client.get_merchandising(product_id)
        except WhatnotApiError as exc:
            log.warning("WHATNOT_BIN_APPLY_STOPPED product=%s reason=%s status=%s problem=%s", product_id,
                        exc.reason, exc.status_code, exc.problem_type)
            results.append({"product_id": product_id, "status": "STOPPED", **_failure(exc)})
            return {"mode": "APPLY", "stopped": True, "results": results}
        # Format and reserve read back; whether Seller Hub shows it active is not in the API.
        set_now = str(after.get("transaction_type") or "").lower() == "buy_it_now" and after.get(
            "reserved_for_live") is False
        if not set_now:
            results.append({"product_id": product_id, "status": "STOPPED", "reason": "NOT_BUY_IT_NOW_AFTER_CALL",
                            "format": after.get("transaction_type"),
                            "reserved_for_live": after.get("reserved_for_live")})
            return {"mode": "APPLY", "stopped": True, "results": results}
        log.info("WHATNOT_BIN_APPLIED product=%s sku=%s actor=%s", product_id, before.get("sku"), user.user_id)
        results.append({"product_id": product_id, "status": "BUY_IT_NOW_SET", "sku": before.get("sku"),
                        "price": before.get("price")})
    return {"mode": "APPLY", "stopped": False, "results": results}
