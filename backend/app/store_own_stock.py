"""Plan 31 P3: mark Shopify products that are Drop Rate's own stock (owner decision 13 Dec 2026).

The basket discount on cards under £2 applies only to Drop Rate's own stock, never to a
consigned or other seller's card (a basket discount lowers the card owner's credited sale).
Shopify sees ownership through one product metafield, ``drop_rate.own_stock`` (boolean, with
a smart-collection condition), which the collection "Singles under £2 (Drop Rate stock)" uses.

* ``true`` only when every live copy linked to the product is owned by a FOUNDER owner;
  any consigned/other copy makes it ``false`` (fails closed).
* Writes only products whose value differs; reads each write back; never deletes anything.
* Runs nightly behind ``TCG_OWN_STOCK_MARKER_ENABLED`` (default off) and from a founders route.

The metafield is not part of the product plan the Shopify sync compares, so the sync neither
overwrites nor flags it (same as ``drop_rate.card_page``).
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Annotated, Any, Literal, Mapping
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from .access_control import require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection

log = logging.getLogger(__name__)

SWITCH = "TCG_OWN_STOCK_MARKER_ENABLED"
NAMESPACE, KEY = "drop_rate", "own_stock"
WRITE_BATCH = 25
READ_BATCH = 100
LOOP_FIRST_DELAY_SECONDS = 20 * 60
LOOP_SECONDS = 24 * 60 * 60
CONFIRMATION = "MARK_OWN_STOCK"

OWNERSHIP_SQL = """
select l.shopify_product_gid as product,
       bool_and(o.owner_type = 'FOUNDER') as own,
       count(*) as copies
from tcg.shopify_inventory_links l
join tcg.owners o on o.id = l.owner_id
where l.sync_state = 'PUBLISHED' and not l.test_mode and l.sold_at is null
  and l.shopify_product_gid is not null
group by l.shopify_product_gid
"""

READ_QUERY = """
query DropRateOwnStock($ids: [ID!]!) {
  nodes(ids: $ids) { ... on Product { id metafield(namespace: "drop_rate", key: "own_stock") { value } } }
}
"""

WRITE_MUTATION = """
mutation DropRateOwnStockSet($metafields: [MetafieldsSetInput!]!) {
  metafieldsSet(metafields: $metafields) { metafields { key value owner { ... on Product { id } } } userErrors { field message } }
}
"""


def enabled() -> bool:
    return os.getenv(SWITCH, "false").strip().lower() in {"1", "true", "yes", "on"}


def wanted_values(rows: list[Mapping[str, Any]]) -> dict[str, str]:
    """{product gid: "true"/"false"}: true only when every live copy is founder stock."""
    return {str(row["product"]): ("true" if row["own"] is True else "false") for row in rows if row.get("product")}


async def apply_marks(client: Any, wanted: Mapping[str, str], *, apply: bool,
                      sleep=asyncio.sleep) -> dict[str, Any]:
    counts = {"products": len(wanted), "own_stock": sum(1 for v in wanted.values() if v == "true"),
              "to_change": 0, "written": 0, "unchanged": 0, "errors": 0}
    items = sorted(wanted.items())
    changes: list[tuple[str, str]] = []
    for start in range(0, len(items), READ_BATCH):
        chunk = items[start:start + READ_BATCH]
        try:
            data = await client.graphql(query=READ_QUERY, variables={"ids": [gid for gid, _ in chunk]})
        except Exception as exc:  # noqa: BLE001 - count and carry on
            counts["errors"] += len(chunk)
            log.warning("OWN_STOCK_READ_FAILED type=%s", type(exc).__name__)
            continue
        current = {str(n["id"]): ((n.get("metafield") or {}).get("value"))
                   for n in data.get("nodes") or [] if n and n.get("id")}
        for gid, value in chunk:
            if gid not in current:
                continue  # not a live Shopify product any more
            if current[gid] == value:
                counts["unchanged"] += 1
            else:
                changes.append((gid, value))
    counts["to_change"] = len(changes)
    if not apply:
        return counts
    for start in range(0, len(changes), WRITE_BATCH):
        batch = changes[start:start + WRITE_BATCH]
        try:
            result = (await client.graphql(query=WRITE_MUTATION, variables={"metafields": [
                {"ownerId": gid, "namespace": NAMESPACE, "key": KEY, "type": "boolean", "value": value}
                for gid, value in batch]})).get("metafieldsSet") or {}
            if result.get("userErrors"):
                raise RuntimeError("metafieldsSet refused")
            echoed = {str((m.get("owner") or {}).get("id")): str(m.get("value")) for m in result.get("metafields") or []}
            if any(echoed.get(gid) != value for gid, value in batch):
                raise RuntimeError("read-back differs")
            counts["written"] += len(batch)
        except Exception as exc:  # noqa: BLE001 - one bad batch never stops the rest
            counts["errors"] += len(batch)
            log.warning("OWN_STOCK_WRITE_FAILED type=%s", type(exc).__name__)
        await sleep(0.25)
    return counts


async def run_pass(pool: Any, client: Any, actor_user_id: UUID, *, apply: bool, sleep=asyncio.sleep) -> dict[str, Any]:
    async with user_connection(pool, actor_user_id, f"own-stock:{uuid4()}", readonly_snapshot=True) as connection:
        rows = [dict(r) for r in await connection.fetch(OWNERSHIP_SQL)]
    counts = await apply_marks(client, wanted_values(rows), apply=apply, sleep=sleep)
    log.info("OWN_STOCK_PASS apply=%s %s", apply, counts)
    return {"mode": "APPLY" if apply else "DRY_RUN", "counts": counts}


async def run_loop(pool: Any, settings: Any, actor_user_id: str) -> None:
    """Nightly: keep ``drop_rate.own_stock`` right as stock is listed, sold or consigned."""
    from .shopify_one_off_jobs import shopify_client_for
    await asyncio.sleep(LOOP_FIRST_DELAY_SECONDS)
    while True:
        if enabled():
            try:
                client = shopify_client_for(settings)
                async with client.session():
                    await run_pass(pool, client, UUID(str(actor_user_id)), apply=True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - background loop must keep running
                log.error("OWN_STOCK_PASS_FAILED type=%s", type(exc).__name__)
        await asyncio.sleep(LOOP_SECONDS)


router = APIRouter(prefix="/api/v1/founder/own-stock", tags=["own-stock"],
                   dependencies=[Depends(require_platform_admin_request)])


class OwnStockRun(BaseModel):
    confirm: Literal["MARK_OWN_STOCK"]


async def _pass(request: Request, user: AuthenticatedUser, *, apply: bool) -> dict[str, Any]:
    from .shopify_one_off_jobs import shopify_client_for
    async with user_connection(request.app.state.db_pool, user.user_id, f"own-stock-check:{uuid4()}",
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
    client = shopify_client_for(request.app.state.settings)
    async with client.session():
        return await run_pass(request.app.state.db_pool, client, user.user_id, apply=apply)


@router.get("/report")
async def own_stock_report(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Dry run: how many products are Drop Rate's own stock and how many marks would change."""
    return await _pass(request, user, apply=False) | {"enabled": enabled()}


@router.post("/run")
async def own_stock_run(payload: OwnStockRun, request: Request,
                        user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Write the marks now (same as the nightly pass)."""
    return await _pass(request, user, apply=True)
