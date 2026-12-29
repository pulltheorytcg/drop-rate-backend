"""The eBay shop's own categories, and each listing's place in them (owner request 29 Dec 2026).

Drop Rate's eBay shop had no categories, so every listing sat in one flat
list. This module does three things, all through eBay's official APIs:

1. creates the fixed category layout below on the shop (Stores API);
2. files each new listing into its category when it is published;
3. files the listings already live, in batches, with a dry run first.

Where a card goes is decided here from the card's own record (game, language,
graded or not), never from its title and never by eBay, Shopify or n8n.

Fails closed. A card whose game or language the layout does not cover is not
filed and is reported; it is never put in a "nearest" category. A category
that is not on the shop is never named on a listing. Nothing on the shop is
renamed, moved or deleted. A listing's price, quantity and every other field
are sent back exactly as eBay holds them, and read back afterwards.

Needs eBay's ``sell.stores`` scope, which a connection made before this date
does not hold: the owner reconnects eBay once with the switch on.
Off unless ``TCG_EBAY_SHOP_CATEGORIES_ENABLED=true``.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from .access_control import require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .ebay_sell_client import SELL_STORES_SCOPE, EbayApiError, EbaySellApiError
from .ebay_seller_connection import seller_client, shop_categories_enabled
from .ownership import current_owner as _owner
from .settings import get_settings

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/ebay/shop-categories", tags=["ebay-shop-categories"])

enabled = shop_categories_enabled

# The shop's layout: top-level category -> its sub-categories (none = listings
# sit directly in it). eBay allows 35 characters a name and three levels.
LAYOUT: dict[str, tuple[str, ...]] = {
    "Pokémon": ("English", "Japanese"),
    "One Piece": ("English", "Japanese"),
    "Dragon Ball": (),
    "Graded Cards": (),
}
GRADED = "Graded Cards"
_GAMES = {
    "pokemon": "Pokémon", "pokémon": "Pokémon", "pokemon tcg": "Pokémon", "pokémon tcg": "Pokémon",
    "one piece": "One Piece", "one piece card game": "One Piece",
    "dragon ball super": "Dragon Ball", "dragon ball super masters": "Dragon Ball",
    "dragon ball super fusion world": "Dragon Ball",
}
_LANGUAGES = {"en": "English", "english": "English", "jp": "Japanese", "ja": "Japanese", "japanese": "Japanese"}
_READ_ONLY_OFFER_KEYS = frozenset({"offerId", "status", "listing", "listingId", "warnings"})
TASK_POLLS = 20
TASK_POLL_SECONDS = 1.5
TREE_CACHE_SECONDS = 600.0

_sleep = asyncio.sleep
_tree_cache: dict[str, tuple[float, dict[str, str]]] = {}


class ShopCategoryError(RuntimeError):
    """A shop-category step that stopped; ``code`` is safe to show."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _clean(value: object) -> str:
    return " ".join(str(value or "").split())


def layout_paths() -> list[str]:
    """Every category of the layout as an eBay path, parents before children."""
    paths: list[str] = []
    for top, children in LAYOUT.items():
        paths.append(f"/{top}")
        paths.extend(f"/{top}/{child}" for child in children)
    return paths


def category_paths(item: dict[str, Any]) -> list[str]:
    """Where one card belongs on the shop: at most two paths, or none.

    A single card goes under its game (and language, where the game is split
    by language). A graded card is also listed under Graded Cards; eBay allows
    a listing two shop categories. Anything the layout does not cover returns
    its known part only, or nothing.
    """
    if _clean(item.get("product_type")).upper() != "CARD":
        return []
    paths: list[str] = []
    top = _GAMES.get(_clean(item.get("game")).casefold())
    if top is not None:
        children = LAYOUT[top]
        if not children:
            paths.append(f"/{top}")
        else:
            language = _LANGUAGES.get(_clean(item.get("language")).casefold())
            if language in children:
                paths.append(f"/{top}/{language}")
    if _clean(item.get("grading_company")) or _clean(item.get("grade")):
        paths.append(f"/{GRADED}")
    return paths


def _key(path: str) -> str:
    return "/".join(_clean(part).casefold() for part in str(path).strip().strip("/").split("/"))


def tree_paths(rows: Any) -> dict[str, str]:
    """eBay's category tree as {normalised path: category ID}. Bad data raises."""
    found: dict[str, str] = {}

    def walk(nodes: Any, prefix: str, depth: int) -> None:
        if nodes is None:
            return
        if not isinstance(nodes, list) or depth > 3:
            raise ShopCategoryError("EBAY_CATEGORY_TREE_INVALID")
        for node in nodes:
            name = _clean(node.get("categoryName")) if isinstance(node, dict) else ""
            category_id = _clean(node.get("categoryId")) if isinstance(node, dict) else ""
            if not name or not category_id or "/" in name:
                raise ShopCategoryError("EBAY_CATEGORY_TREE_INVALID")
            key = f"{prefix}/{name.casefold()}" if prefix else name.casefold()
            if key in found:
                raise ShopCategoryError("EBAY_CATEGORY_TREE_AMBIGUOUS")
            found[key] = category_id
            walk(node.get("childrenCategories"), key, depth + 1)

    walk(rows, "", 1)
    return found


def missing_paths(tree: dict[str, str]) -> list[str]:
    return [path for path in layout_paths() if _key(path) not in tree]


def _same_paths(current: Any, target: list[str]) -> bool:
    if not isinstance(current, list):
        return False
    return [_key(str(path)) for path in current] == [_key(path) for path in target]


async def read_tree(client: Any) -> dict[str, str]:
    return tree_paths(await client.get_store_categories())


async def ensure_layout(client: Any, *, dry_run: bool) -> dict[str, Any]:
    """Add the layout's missing categories, one at a time, parents first.

    eBay applies each change in the background and refuses a second change
    while one is pending, so each is waited for and read back before the
    next. Safe to run again: categories already there are left alone.
    """
    tree = await read_tree(client)
    result: dict[str, Any] = {
        "dry_run": dry_run, "already_there": [p for p in layout_paths() if _key(p) in tree],
        "missing": missing_paths(tree), "created": [], "error": None,
    }
    if dry_run:
        return result
    for path in list(result["missing"]):
        parent, _, name = path.rpartition("/")
        try:
            parent_id = tree[_key(parent)] if parent else None
            task_id = await client.add_store_category(name, parent_category_id=parent_id)
            tree = await _wait_for(client, path, task_id)
        except ShopCategoryError as exc:
            result["error"] = {"category": path, "code": exc.code}
            break
        except (EbayApiError, KeyError) as exc:
            result["error"] = {"category": path, "code": f"EBAY_{getattr(exc, 'status_code', None) or 'FAILED'}"}
            break
        result["created"].append(path)
        result["missing"].remove(path)
    _tree_cache.clear()
    return result


async def _wait_for(client: Any, path: str, task_id: str | None) -> dict[str, str]:
    for _attempt in range(TASK_POLLS):
        if task_id:
            status = _clean((await client.get_store_task(task_id)).get("status")).upper()
            if status == "FAILED":
                raise ShopCategoryError("EBAY_CATEGORY_TASK_FAILED")
            if status != "COMPLETED":
                await _sleep(TASK_POLL_SECONDS)
                continue
        tree = await read_tree(client)
        if _key(path) in tree:
            return tree
        await _sleep(TASK_POLL_SECONDS)
    raise ShopCategoryError("EBAY_CATEGORY_TASK_NOT_CONFIRMED")


async def publish_category_names(client: Any, effective: Any, item: dict[str, Any]) -> list[str]:
    """Shop categories to name on a listing being published; [] means name none.

    Never stops a publication: switch off, scope not granted, eBay unreadable
    or a category not on the shop all mean the listing is published as it
    always was, without a shop category. The tree is re-read every 10 minutes.
    """
    if not enabled() or SELL_STORES_SCOPE not in tuple(getattr(effective, "granted_scopes", ()) or ()):
        return []
    target = category_paths(item)
    if not target:
        return []
    cache_key = str(getattr(effective, "connection_id", None))
    cached = _tree_cache.get(cache_key)
    try:
        if cached is None or time.monotonic() - cached[0] > TREE_CACHE_SECONDS:
            cached = (time.monotonic(), await read_tree(client))
            _tree_cache[cache_key] = cached
    except (EbayApiError, ShopCategoryError, RuntimeError) as exc:
        log.warning("EBAY_SHOP_CATEGORY_READ_FAILED type=%s", type(exc).__name__)
        return []
    if any(_key(path) not in cached[1] for path in target):
        log.warning("EBAY_SHOP_CATEGORY_NOT_ON_SHOP")
        return []
    return target


LIVE_LINKS_SQL = """
select l.id, l.offer_id, l.sku, p.product_type, p.game, i.language,
       i.grading_company, i.grade
from tcg.ebay_inventory_links l
join tcg.inventory_items i on i.id=l.inventory_id and i.owner_id=l.owner_id
join tcg.catalogue_products p on p.id=i.catalogue_id
where l.owner_id=$1 and l.state='LIVE' and l.offer_id is not null
order by l.published_at, l.id
"""


class SetupRequest(BaseModel):
    dry_run: bool = True


class FileListingsRequest(BaseModel):
    dry_run: bool = True
    limit: int = Field(default=25, ge=1, le=50)
    offset: int = Field(default=0, ge=0, le=100000)


async def _ready_client(request: Request, user: AuthenticatedUser) -> tuple[Any, Any, Any]:
    """(owner, eBay client, connection) or a 409 that says what is missing."""
    if not enabled():
        raise HTTPException(status_code=409, detail="eBay shop categories are switched off")
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        owner = await _owner(connection)
    try:
        client, effective = await seller_client(request.app.state.db_pool, get_settings(), owner_id=owner["id"])
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail="eBay seller connection is not ready") from exc
    if SELL_STORES_SCOPE not in effective.granted_scopes:
        raise HTTPException(
            status_code=409,
            detail="Reconnect eBay once so Drop Rate may manage the shop's categories",
        )
    return owner, client, effective


def _ebay_failure(exc: Exception) -> HTTPException:
    code = exc.code if isinstance(exc, ShopCategoryError) else f"EBAY_{getattr(exc, 'status_code', None) or 'FAILED'}"
    return HTTPException(status_code=502, detail={"message": "eBay shop categories could not be read", "code": code})


@router.get("", dependencies=[Depends(require_platform_admin_request)])
async def shop_category_status(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict[str, Any]:
    """Read only: the layout, and (once reconnected) what the shop has of it."""
    result: dict[str, Any] = {
        "enabled": enabled(), "layout": layout_paths(),
        "scope_granted": False, "on_shop": None, "missing": None,
    }
    if not enabled():
        return result
    try:
        _owner_row, client, _effective = await _ready_client(request, user)
    except HTTPException as exc:
        result["blocked"] = exc.detail
        return result
    result["scope_granted"] = True
    try:
        tree = await read_tree(client)
    except (EbayApiError, ShopCategoryError) as exc:
        raise _ebay_failure(exc) from exc
    result["on_shop"] = [path for path in layout_paths() if _key(path) in tree]
    result["missing"] = missing_paths(tree)
    return result


@router.post("/setup", dependencies=[Depends(require_platform_admin_request)])
async def set_up_shop_categories(
    payload: SetupRequest,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict[str, Any]:
    """Create the layout's missing categories on the shop (dry run by default)."""
    owner, client, effective = await _ready_client(request, user)
    try:
        result = await ensure_layout(client, dry_run=payload.dry_run)
    except (EbayApiError, ShopCategoryError) as exc:
        raise _ebay_failure(exc) from exc
    if result["created"]:
        # The audit table takes listing-level entities only (no schema change
        # here); the shop-level change is logged, and each listing filed
        # afterwards is audited row by row.
        log.info(
            "EBAY_SHOP_CATEGORIES_CREATED owner=%s actor=%s connection=%s created=%s",
            owner["id"], user.user_id, effective.connection_id, json.dumps(result["created"]),
        )
    return result


@router.post("/file-listings", dependencies=[Depends(require_platform_admin_request)])
async def file_live_listings(
    payload: FileListingsRequest,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict[str, Any]:
    """File live eBay listings into their shop categories, a batch at a time.

    The dry run reads Drop Rate's records and the shop's category tree only
    and changes nothing. A real run re-reads each offer from eBay, sends it
    back unchanged apart from its shop categories, and reads it back: price
    and quantity must be as they were. Listings already filed are left alone,
    so a batch can be run again. ``next_offset`` is where the next batch starts.
    """
    from .ebay_sales import _offer_is_live, _offer_price_minor

    owner, client, _effective = await _ready_client(request, user)
    pool = request.app.state.db_pool
    async with user_connection(pool, user.user_id, request.state.request_id) as connection:
        rows = [dict(row) for row in await connection.fetch(LIVE_LINKS_SQL, owner["id"])]
    try:
        tree = await read_tree(client)
    except (EbayApiError, ShopCategoryError) as exc:
        raise _ebay_failure(exc) from exc

    plan: dict[str, int] = {}
    not_covered: list[str] = []
    for row in rows:
        row["target"] = category_paths(row)
        for path in row["target"]:
            plan[path] = plan.get(path, 0) + 1
        if not row["target"]:
            not_covered.append(str(row["sku"]))
    batch = rows[payload.offset: payload.offset + payload.limit]
    end = payload.offset + len(batch)
    result: dict[str, Any] = {
        "dry_run": payload.dry_run, "live": len(rows), "plan": plan,
        "not_covered": len(not_covered), "not_covered_skus": not_covered[:50],
        "categories_missing_on_shop": missing_paths(tree),
        "filed": [], "already_filed": 0, "skipped": [], "errors": [],
        "next_offset": end if end < len(rows) else None,
    }
    if payload.dry_run:
        result["preview"] = [{"sku": row["sku"], "categories": row["target"]} for row in batch]
        return result

    for row in batch:
        sku, target, offer_id = str(row["sku"]), row["target"], str(row["offer_id"])
        if not target:
            result["skipped"].append({"sku": sku, "reason": "no category for this card"})
            continue
        if any(_key(path) not in tree for path in target):
            result["skipped"].append({"sku": sku, "reason": "category is not on the shop"})
            continue
        try:
            offer = await client.get_offer(offer_id)
            if not _offer_is_live(offer) or int(offer.get("availableQuantity") or 0) < 1:
                result["skipped"].append({"sku": sku, "reason": "not live on eBay"})
                continue
            before = offer.get("storeCategoryNames") or []
            if _same_paths(before, target):
                result["already_filed"] += 1
                continue
            body = {key: value for key, value in offer.items() if key not in _READ_ONLY_OFFER_KEYS}
            body["storeCategoryNames"] = target
            await client.update_offer(offer_id, body)
            verified = await client.get_offer(offer_id)
            if (
                not _offer_is_live(verified)
                or not _same_paths(verified.get("storeCategoryNames"), target)
                or _offer_price_minor(verified) != _offer_price_minor(offer)
                or verified.get("availableQuantity") != offer.get("availableQuantity")
            ):
                raise EbaySellApiError("eBay shop category change could not be verified")
        except (EbaySellApiError, ValueError, TypeError) as exc:
            result["errors"].append({"sku": sku, "error": str(getattr(exc, "detail", exc))[:200]})
            continue
        async with user_connection(pool, user.user_id, request.state.request_id) as connection:
            await connection.execute(
                """
                insert into tcg.marketplace_audit_events(
                  owner_id, actor_user_id, action, entity_type, entity_id, old_values, new_values, notes
                ) values ($1,$2,'EBAY_SHOP_CATEGORY_SET','EBAY_INVENTORY_LINK',$3,$4::jsonb,$5::jsonb,$6)
                """,
                owner["id"], user.user_id, row["id"],
                json.dumps({"store_categories": before if isinstance(before, list) else []}),
                json.dumps({"store_categories": target}),
                "eBay listing filed in its shop category; verified by eBay read-back",
            )
        result["filed"].append({"sku": sku, "categories": target})
    return result
