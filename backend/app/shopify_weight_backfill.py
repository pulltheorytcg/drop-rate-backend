"""Put the right shipping weight on Drop Rate's live Shopify listings.

Whatnot's Shopify sales channel refuses products without a weight (4 Dec
2026). Cause, read on the live store: every listing made in September by the
catalogue bootstrap (``shopify_catalogue_bootstrap``, productSet without a
measurement) and the shared listings later built on those products have weight
0 lb. Listings made by the publisher since then carry the seller's profile
weight (40 g raw card). The bootstrap now sends the weight too.

The weight always comes from the seller's own active shipping profile
(``tcg.shopify_shipping_profiles``) for the item's profile key, exactly as the
publisher uses (``shopify_completeness.shipping_profile_key`` and
``normalise_shipping_profile``): there is no second table of numbers.

Founder routes (platform admin):

* ``GET  .../report``: dry run. Reads the linked live variants and their
  current Shopify weight; counts by profile key and by reason. Writes nothing.
* ``POST .../apply``: needs the confirmation word. Changes only the inventory
  item's weight and unit (``inventoryItemUpdate`` measurement) on variants
  whose weight is zero, missing or differs from the profile; at most 50 per
  call, paced, inside a time budget, each re-read first (idempotent) and read
  back after. Resumable with ``after`` (the last variant id handled). No price,
  stock, status, picture or publication change. Every change is logged.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Annotated, Any, Literal, Mapping
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from .access_control import require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .settings import get_settings
from .shopify_client import ShopifyApiError
from .shopify_completeness import normalise_shipping_profile, shipping_profile_key

logger = logging.getLogger(__name__)

CONFIRMATION = "SET_SHIPPING_WEIGHTS"
MAX_APPLY = 50
READ_BATCH = 50
APPLY_TIME_BUDGET_SECONDS = 45.0
PACE_SECONDS = 0.25
clock = time.monotonic
sleep = asyncio.sleep

# Live linked listings with what decides their profile key. A pooled listing
# has several links on one variant: every member must agree on the profile.
CANDIDATES_SQL = """
select l.shopify_variant_gid as variant_gid,l.shopify_inventory_item_gid as inventory_item_gid,
       l.shopify_product_gid as product_gid,l.owner_id,
       p.product_type,p.game,i.grading_company,i.grade,i.catalogue_id
from tcg.shopify_inventory_links l
join tcg.inventory_items i on i.id=l.inventory_id
join tcg.catalogue_products p on p.id=i.catalogue_id
where not l.test_mode and l.sync_state='PUBLISHED'
  and l.shopify_variant_gid is not null and l.shopify_inventory_item_gid is not null
order by l.shopify_variant_gid
"""
PROFILES_SQL = "select * from tcg.shopify_shipping_profiles where active"

VARIANTS_QUERY = """
query DropRateVariantWeights($ids: [ID!]!) {
  nodes(ids: $ids) {
    ... on ProductVariant {
      id
      inventoryItem { id measurement { weight { value unit } } }
    }
  }
}
"""
WEIGHT_MUTATION = """
mutation DropRateInventoryItemWeight($id: ID!, $input: InventoryItemInput!) {
  inventoryItemUpdate(id: $id, input: $input) {
    inventoryItem { id measurement { weight { value unit } } }
    userErrors { field message }
  }
}
"""


def plan_variants(rows: list[Mapping[str, Any]], profiles: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """One entry per live variant: its expected weight from the seller's profile, or why there is none."""
    by_owner = {(str(p["owner_id"]), str(p["profile_key"])): p for p in profiles}
    variants: dict[str, dict[str, Any]] = {}
    for row in rows:
        key = shipping_profile_key(row)
        entry = variants.setdefault(str(row["variant_gid"]), {
            "variant_gid": str(row["variant_gid"]), "inventory_item_gid": str(row["inventory_item_gid"]),
            "product_gid": str(row["product_gid"]), "keys": set(), "specs": set(), "items": set()})
        entry["keys"].add((str(row["owner_id"]), key))
        entry["items"].add(str(row["inventory_item_gid"]))
        spec = normalise_shipping_profile(by_owner.get((str(row["owner_id"]), key)), expected_key=key)
        entry["specs"].add(None if spec is None else (spec["weight"]["value"], spec["weight"]["unit"]))
    planned = []
    for entry in variants.values():
        keys = sorted(entry.pop("keys"))
        specs = entry.pop("specs")
        items = entry.pop("items")
        entry["profile_key"] = keys[0][1] if len({k for _, k in keys}) == 1 else "MIXED"
        if len(items) != 1:
            entry.update(expected=None, reason="LINKS_DISAGREE_ON_INVENTORY_ITEM")
        elif None in specs:
            entry.update(expected=None, reason="NO_ACTIVE_SHIPPING_PROFILE")
        elif len(specs) != 1:
            entry.update(expected=None, reason="MEMBERS_DISAGREE_ON_WEIGHT")
        else:
            value, unit = next(iter(specs))
            entry.update(expected={"value": float(value), "unit": unit}, reason=None)
        planned.append(entry)
    return sorted(planned, key=lambda e: e["variant_gid"])


def classify(entry: Mapping[str, Any], remote: Mapping[str, Any] | None) -> str:
    """OK, or why this variant needs (or cannot get) a weight change."""
    if entry.get("reason"):
        return str(entry["reason"])
    if not isinstance(remote, Mapping):
        return "VARIANT_NOT_FOUND"
    item = remote.get("inventoryItem")
    if not isinstance(item, Mapping) or str(item.get("id")) != entry["inventory_item_gid"]:
        return "INVENTORY_ITEM_MISMATCH"
    weight = (item.get("measurement") or {}).get("weight") if isinstance(item.get("measurement"), Mapping) else None
    try:
        value = float(weight.get("value")) if isinstance(weight, Mapping) else 0.0
    except (TypeError, ValueError):
        value = 0.0
    if value <= 0:
        return "ZERO_OR_MISSING"
    expected = entry["expected"]
    if abs(value - expected["value"]) > 0.000001 or str(weight.get("unit")) != expected["unit"]:
        return "DIFFERS_FROM_PROFILE"
    return "OK"


NEEDS_CHANGE = frozenset({"ZERO_OR_MISSING", "DIFFERS_FROM_PROFILE"})


async def read_remote(shopify: Any, variant_ids: list[str]) -> dict[str, Mapping[str, Any]]:
    remote: dict[str, Mapping[str, Any]] = {}
    for start in range(0, len(variant_ids), READ_BATCH):
        data = await shopify.graphql(query=VARIANTS_QUERY, variables={"ids": variant_ids[start:start + READ_BATCH]})
        nodes = (data or {}).get("nodes")
        if not isinstance(nodes, list):
            raise ShopifyApiError("Shopify variant read returned an invalid response")
        for node in nodes:
            if isinstance(node, Mapping) and node.get("id"):
                remote[str(node["id"])] = node
    return remote


async def report(shopify: Any, planned: list[dict[str, Any]]) -> dict[str, Any]:
    remote = await read_remote(shopify, [e["variant_gid"] for e in planned])
    by_reason: dict[str, int] = {}
    by_profile: dict[str, dict[str, int]] = {}
    to_change = []
    for entry in planned:
        reason = classify(entry, remote.get(entry["variant_gid"]))
        by_reason[reason] = by_reason.get(reason, 0) + 1
        bucket = by_profile.setdefault(entry["profile_key"], {})
        bucket[reason] = bucket.get(reason, 0) + 1
        if reason in NEEDS_CHANGE:
            to_change.append(entry["variant_gid"])
    return {"live_variants": len(planned), "by_reason": by_reason, "by_profile_key": by_profile,
            "needs_change": len(to_change), "first_variant_ids": to_change[:MAX_APPLY]}


async def apply(shopify: Any, planned: list[dict[str, Any]], *, limit: int, after: str | None) -> dict[str, Any]:
    """Set the profile weight on the next ``limit`` variants that need it (after ``after``)."""
    deadline = clock() + APPLY_TIME_BUDGET_SECONDS
    queue = [e for e in planned if after is None or e["variant_gid"] > after]
    results: list[dict[str, Any]] = []
    changed = 0
    last = after
    for entry in queue:
        if changed >= limit or clock() >= deadline:
            break
        last = entry["variant_gid"]
        try:
            before = (await read_remote(shopify, [entry["variant_gid"]])).get(entry["variant_gid"])
            reason = classify(entry, before)
            if reason == "OK":
                continue  # already right: idempotent
            if reason not in NEEDS_CHANGE:
                results.append({"variant_gid": entry["variant_gid"], "status": "SKIPPED", "reason": reason})
                continue
            expected = entry["expected"]
            data = await shopify.graphql(query=WEIGHT_MUTATION, variables={
                "id": entry["inventory_item_gid"],
                "input": {"measurement": {"weight": {"value": expected["value"], "unit": expected["unit"]}}}})
            payload = (data or {}).get("inventoryItemUpdate")
            if not isinstance(payload, Mapping):
                raise ShopifyApiError("Shopify weight update returned an invalid response")
            if payload.get("userErrors"):
                raise ShopifyApiError("Shopify rejected the weight: "
                                      + "; ".join(str(e.get("message") or "") for e in payload["userErrors"]
                                                  if isinstance(e, Mapping))[:300])
            after_read = (await read_remote(shopify, [entry["variant_gid"]])).get(entry["variant_gid"])
            verified = classify(entry, after_read) == "OK"
        except (ShopifyApiError, ValueError, RuntimeError) as exc:
            results.append({"variant_gid": entry["variant_gid"], "status": "ERROR",
                            "reason": type(exc).__name__, "detail": str(exc)[:300]})
            logger.error("SHOPIFY_WEIGHT_BACKFILL_ERROR variant=%s reason=%s", entry["variant_gid"], type(exc).__name__)
            continue
        changed += 1
        status = "SET" if verified else "NOT_VERIFIED"
        results.append({"variant_gid": entry["variant_gid"], "status": status, "from": reason,
                        "weight": entry["expected"], "profile_key": entry["profile_key"]})
        logger.info("SHOPIFY_WEIGHT_BACKFILL variant=%s item=%s status=%s from=%s weight=%s %s",
                    entry["variant_gid"], entry["inventory_item_gid"], status, reason,
                    entry["expected"]["value"], entry["expected"]["unit"])
        await sleep(PACE_SECONDS)
    remaining = [e for e in queue if e["variant_gid"] > (last or "")]
    counts: dict[str, int] = {}
    for row in results:
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    return {"results": results, "counts": counts, "next_after": last if remaining else None,
            "finished": not remaining}


router = APIRouter(prefix="/api/v1/founder/shopify/shipping-weights", tags=["shopify"],
                   dependencies=[Depends(require_platform_admin_request)])


class WeightApply(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: Literal["SET_SHIPPING_WEIGHTS"]
    limit: int = Field(default=25, ge=1, le=MAX_APPLY)
    after: str | None = Field(default=None, pattern=r"^gid://shopify/ProductVariant/[1-9][0-9]{0,19}$")


async def _planned(request: Request, user: AuthenticatedUser) -> list[dict[str, Any]]:
    request_id = getattr(request.state, "request_id", None) or f"shopify-weights:{uuid4()}"
    async with user_connection(request.app.state.db_pool, user.user_id, request_id) as connection:
        await require_platform_admin(connection)
        rows = [dict(r) for r in await connection.fetch(CANDIDATES_SQL)]
        profiles = [dict(r) for r in await connection.fetch(PROFILES_SQL)]
    return plan_variants(rows, profiles)


def _client():
    from .shopify_one_off_jobs import shopify_client_for
    return shopify_client_for(get_settings())


@router.get("/report")
async def shipping_weight_report(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Dry run: live listings by profile key and weight state. Changes nothing."""
    planned = await _planned(request, user)
    client = _client()
    try:
        async with client.session():
            result = await report(client, planned)
    except ShopifyApiError as exc:
        raise HTTPException(status_code=502, detail="Shopify could not be read: " + type(exc).__name__) from exc
    return {"mode": "DRY_RUN", **result, "apply": {"confirm": CONFIRMATION, "max_per_call": MAX_APPLY},
            "note": "Nothing was changed. Apply sets only the weight and unit from each seller's shipping profile."}


@router.post("/apply")
async def shipping_weight_apply(payload: WeightApply, request: Request,
                                user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Set the profile weight on the next variants that need it (bounded, paced, resumable)."""
    planned = await _planned(request, user)
    client = _client()
    async with client.session():
        result = await apply(client, planned, limit=payload.limit, after=payload.after)
    logger.info("SHOPIFY_WEIGHT_BACKFILL_RUN actor=%s counts=%s next_after=%s",
                user.user_id, result["counts"], result["next_after"])
    return {"mode": "APPLY", **result}
