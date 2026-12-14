"""Shared price of a pooled Shopify listing (rule: docs/PRICING_RULES.md, "Pooled listings").

A pooled listing is one Shopify product/variant shared by several physical copies (listing
key ``shopify-pool:...``). Shopify holds one price for it, so the per-copy price paths skip
it. This is the listing-level path:

* ``tcg.shopify_pool_price_plan`` says, per pooled listing, whether its copies agree on one
  owner-set Store Price (status ``READY``) or must be held (``HELD_*``) and why.
* For a ``READY`` listing the shared price is written to Shopify, read back, and recorded on
  every copy by ``tcg.record_shopify_pool_price``.

It never computes a price: the only price written is the Store Price its owners set, and
only when every live copy carries that same price (so no copy, a consignor's included, is
ever sold below its own Store Price). Copies that disagree are held and reported; they are
never averaged or split here.

Runs as a step of the automatic Shopify sync behind ``TCG_POOL_PRICE_SYNC_ENABLED`` (default
off), and from two founder routes: a dry run (with each listing's live Shopify price) and an
apply limited to named listings.
"""

from __future__ import annotations

import asyncio
import logging
import os
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any, Iterable, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from .access_control import require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection

log = logging.getLogger(__name__)

SWITCH = "TCG_POOL_PRICE_SYNC_ENABLED"
PASS_LIMIT = 25
READ_BATCH = 100
CONFIRMATION = "SYNC_POOL_PRICES"

PLAN_SQL = "select tcg.shopify_pool_price_plan($1::text[])"
RECORD_SQL = "select tcg.record_shopify_pool_price($1,$2,$3::jsonb,$4,$5)"

PRICE_QUERY = """
query DropRatePoolPrices($ids: [ID!]!) {
  nodes(ids: $ids) { ... on ProductVariant { id price } }
}
"""

# Listing states (tcg.shopify_pool_price_plan) that need the owner, not the sync.
HELD = {
    "HELD_SEVERAL_VARIANTS": "the copies point at more than one Shopify variant",
    "HELD_NO_STORE_PRICE": "a copy has no selling price",
    "HELD_NOT_FOR_SALE": "a copy is no longer approved for sale",
    "HELD_PRICES_DISAGREE": "the copies have different selling prices",
    "HELD_BELOW_FLOOR": "the selling price is below the £1.00 floor",
}


def enabled() -> bool:
    return os.getenv(SWITCH, "false").strip().lower() in {"1", "true", "yes", "on"}


def _money(minor: int) -> str:
    return f"{Decimal(minor) / Decimal(100):.2f}"


def _minor(value: object) -> int | None:
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if amount < 0:
        return None
    return int((amount * 100).to_integral_value())


def _as_list(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, str):
        import json
        value = json.loads(value)
    return [dict(row) for row in value] if isinstance(value, list) else []


async def load_plan(pool: Any, listing_keys: Iterable[str] | None = None) -> list[dict[str, Any]]:
    keys = list(listing_keys) if listing_keys is not None else None
    async with pool.acquire() as connection:
        value = await connection.fetchval(PLAN_SQL, keys)
    return _as_list(value)


async def read_shopify_prices(client: Any, variant_gids: list[str]) -> dict[str, int | None]:
    """{variant gid: live Shopify price in pence}; a variant Shopify does not return is left out."""
    prices: dict[str, int | None] = {}
    for start in range(0, len(variant_gids), READ_BATCH):
        chunk = variant_gids[start:start + READ_BATCH]
        data = await client.graphql(query=PRICE_QUERY, variables={"ids": chunk})
        for node in data.get("nodes") or []:
            if node and node.get("id"):
                prices[str(node["id"])] = _minor(node.get("price"))
    return prices


def _owners(members: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: dict[str, dict[str, Any]] = {}
    for member in members:
        key = str(member.get("owner_id"))
        entry = seen.setdefault(key, {"owner_id": key, "owner_type": member.get("owner_type"),
                                      "owner_name": member.get("owner_name"), "copies": 0})
        entry["copies"] += 1
    return list(seen.values())


def _summary(listing: dict[str, Any], shopify_price: int | None = None) -> dict[str, Any]:
    members = listing.get("members") or []
    return {
        "listing_key": listing["listing_key"],
        "shopify_product_gid": listing.get("shopify_product_gid"),
        "shopify_variant_gid": listing.get("shopify_variant_gid"),
        "status": listing["status"],
        "reason": HELD.get(listing["status"]),
        "copies": listing.get("copies"),
        "recorded_price_minor": listing.get("recorded_price_minor"),
        "shopify_price_minor": shopify_price,
        "target_price_minor": listing.get("target_price_minor"),
        "owners": _owners(members),
        "copy_prices": [
            {"inventory_code": m.get("inventory_code"), "owner_type": m.get("owner_type"),
             "store_price_minor": m.get("store_price_minor")} for m in members
        ],
    }


async def dry_run(pool: Any, client: Any) -> dict[str, Any]:
    """Every pooled listing whose Shopify price would change, every held one, and any drift.

    Drift: Shopify shows a different price from the one recorded (someone edited Shopify).
    Nothing is written.
    """
    plan = await load_plan(pool)
    live = await read_shopify_prices(client, [str(p["shopify_variant_gid"]) for p in plan
                                              if p.get("shopify_variant_gid")])
    would_change, held, waiting, drift = [], [], [], []
    for listing in plan:
        shop = live.get(str(listing.get("shopify_variant_gid")))
        row = _summary(listing, shop)
        status = listing["status"]
        if status in HELD:
            held.append(row)
        elif status == "READY":
            would_change.append(row)
        elif status == "WAIT_RESERVED":
            waiting.append(row)
        if status == "IN_STEP" and shop is not None and shop != listing.get("target_price_minor"):
            drift.append(row)
    return {
        "mode": "DRY_RUN",
        "enabled": enabled(),
        "pooled_listings": len(plan),
        "would_change": would_change,
        "held": held,
        "waiting_for_checkout": waiting,
        "shopify_differs_from_record": drift,
    }


async def _sync_one(pool: Any, client: Any, listing: dict[str, Any], request_id: str) -> dict[str, Any]:
    key = listing["listing_key"]
    # Look again immediately before writing: anything changed means this plan is stale.
    fresh = await load_plan(pool, [key])
    current = fresh[0] if fresh else None
    if (
        current is None
        or current["status"] != "READY"
        or current.get("target_price_minor") != listing.get("target_price_minor")
        or current.get("shopify_variant_gid") != listing.get("shopify_variant_gid")
        or [(m["link_id"], m["link_version"], m["inventory_id"], m["inventory_version"])
            for m in current.get("members") or []]
        != [(m["link_id"], m["link_version"], m["inventory_id"], m["inventory_version"])
            for m in listing.get("members") or []]
    ):
        return {"listing_key": key, "status": "SUPERSEDED"}
    target = int(current["target_price_minor"])
    if target < 100:  # the plan already holds this; never write below the floor
        return {"listing_key": key, "status": "HELD_BELOW_FLOOR"}
    variant = str(current["shopify_variant_gid"])
    try:
        remote = await client.update_variant_price(
            product_id=str(current["shopify_product_gid"]), variant_id=variant, price=_money(target))
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - one listing never stops the rest
        log.warning("SHOPIFY_POOL_PRICE_WRITE_FAILED listing=%s type=%s", key, type(exc).__name__)
        return {"listing_key": key, "status": "SHOPIFY_ERROR", "retryable": True}
    if str(remote.get("id") or "") != variant:
        return {"listing_key": key, "status": "SHOPIFY_MISMATCH", "detail": "Shopify returned a different variant"}
    written = _minor(remote.get("price"))
    if written is None:
        return {"listing_key": key, "status": "SHOPIFY_MISMATCH", "detail": "Shopify returned an invalid price"}
    # Record what Shopify now holds, even if it is not the planned price.
    async with pool.acquire() as connection:
        recorded = await connection.fetchval(
            RECORD_SQL, key, variant, list(current.get("members") or []), written, request_id)
    recorded = dict(recorded) if isinstance(recorded, dict) else {}
    if written != target:
        return {"listing_key": key, "status": "SHOPIFY_MISMATCH",
                "detail": "Shopify price read-back differs", "recorded": recorded.get("status")}
    return {"listing_key": key, "status": recorded.get("status") or "RETRY_REQUIRED",
            "from_minor": current.get("recorded_price_minor"), "to_minor": target,
            "copies": current.get("copies")}


async def sync_pool_prices(pool: Any, client: Any, *, listing_keys: Iterable[str] | None = None,
                           limit: int = PASS_LIMIT, request_id: str = "") -> dict[str, Any]:
    """Write the shared price of every READY pooled listing (or only the named ones)."""
    if limit < 1 or limit > 100:
        raise ValueError("limit must be between 1 and 100")
    request_id = request_id or f"pool-price-sync:{uuid4()}"
    plan = await load_plan(pool, listing_keys)
    ready = [p for p in plan if p["status"] == "READY"][:limit]
    held = [_summary(p) for p in plan if p["status"] in HELD]
    results = [await _sync_one(pool, client, listing, request_id) for listing in ready]
    counts = {
        "pooled_listings": len(plan),
        "ready": len(ready),
        "synced": sum(1 for r in results if r["status"] == "SYNCED"),
        "recorded_changed_meanwhile": sum(1 for r in results if r["status"] == "RECORDED"),
        "superseded": sum(1 for r in results if r["status"] == "SUPERSEDED"),
        "failed": sum(1 for r in results if r["status"] in {"SHOPIFY_ERROR", "SHOPIFY_MISMATCH"}),
        "held": len(held),
    }
    if held:
        log.warning("SHOPIFY_POOL_PRICE_HELD count=%s statuses=%s", len(held),
                    sorted({h["status"] for h in held}))
    return {"mode": "APPLY", "counts": counts, "results": results, "held": held}


async def automatic_step(pool: Any, client_factory: Any) -> dict[str, Any] | None:
    """Shopify sync step: off unless TCG_POOL_PRICE_SYNC_ENABLED. Never raises."""
    if not enabled():
        return None
    try:
        client = client_factory()
        return (await sync_pool_prices(pool, client))["counts"]
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - must not stop orders, stock or other prices
        log.error("SHOPIFY_POOL_PRICE_SYNC_FAILED type=%s", type(exc).__name__)
        return {"failed_type": type(exc).__name__}


router = APIRouter(prefix="/api/v1/founder/pool-prices", tags=["pool-prices"],
                   dependencies=[Depends(require_platform_admin_request)])


class PoolPriceApply(BaseModel):
    confirm: Literal["SYNC_POOL_PRICES"]
    listing_keys: list[str] = Field(min_length=1, max_length=25)


async def _founder_client(request: Request, user: AuthenticatedUser) -> Any:
    from .shopify_one_off_jobs import shopify_client_for
    async with user_connection(request.app.state.db_pool, user.user_id, f"pool-prices-check:{uuid4()}",
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
    return shopify_client_for(request.app.state.settings)


@router.get("/report")
async def pool_price_report(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Dry run: pooled listings whose Shopify price would change, held ones, and drift."""
    client = await _founder_client(request, user)
    async with client.session():
        return await dry_run(request.app.state.db_pool, client)


@router.post("/apply")
async def pool_price_apply(payload: PoolPriceApply, request: Request,
                           user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Write the shared price of the named pooled listings only (each must be READY)."""
    client = await _founder_client(request, user)
    async with client.session():
        return await sync_pool_prices(request.app.state.db_pool, client,
                                      listing_keys=payload.listing_keys,
                                      limit=len(payload.listing_keys),
                                      request_id=getattr(request.state, "request_id", "") or "")
