"""UI-9: the in-app Shop (owner go-ahead 23 Dec 2026), behind TCG_UI_SHOP_ENABLED, default off.

What it is: a signed-in person browses the store's in-stock items inside the app, builds a basket
and is handed to Shopify's own checkout. Brief: docs/ui/app-redesign-20261223/README.md.

How listings are read: the store's own public product list (``<store>/products.json``), the same
data any visitor's browser reads. No Shopify key is used and nothing is written to Shopify.
Shopify decides what is published and in stock; this module only trims that list for the screen.

How checkout is created: a Shopify cart link (``<store>/cart/<variant>:1,...``). Shopify builds
the cart and takes payment. No payment detail, address or order exists in this app, and there is
no new order path: Drop Rate still learns of a sale only from Shopify's verified webhook.

Sold twice: before the link is given, the list is read again (at most 30 seconds old). An item
no longer in stock is refused by name. Shopify's checkout remains the final guard.

Fails closed: store unreachable or an unreadable answer = no list and no checkout link.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from typing import Annotated, Any

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from .auth import AuthenticatedUser, require_user
from .settings import _failsafe_boolean

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/shop", tags=["shop"])

DEFAULT_STORE = "https://droprate.co.uk"
STORE_RE = re.compile(r"https://[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?")
IMAGE_PREFIX = "https://cdn.shopify.com/"
PAGE_SIZE = 250
MAX_PAGES = 12
LIST_MAX_AGE = 300.0       # browsing
CHECKOUT_MAX_AGE = 30.0    # just before handing over to Shopify
BASKET_MAX = 20
GRADE_RE = re.compile(r"^(PSA|BGS|CGC|ACE|SGC|TAG)\s+\d+(\.5)?\b", re.I)

_cache: dict[str, Any] = {"at": 0.0, "items": None}
_lock = asyncio.Lock()


def enabled() -> bool:
    return _failsafe_boolean("TCG_UI_SHOP_ENABLED", False)


def store_url() -> str | None:
    value = (os.getenv("TCG_UI_SHOP_STORE_URL") or DEFAULT_STORE).strip().rstrip("/")
    return value if STORE_RE.fullmatch(value) else None


def _minor(value: Any) -> int | None:
    text = str(value or "").strip()
    if not re.fullmatch(r"\d{1,7}(\.\d{1,2})?", text):
        return None
    pounds, _, pence = text.partition(".")
    return int(pounds) * 100 + int((pence + "00")[:2])


def _tag(tags: list[str], prefix: str) -> str | None:
    for tag in tags:
        if tag.startswith(prefix) and tag[len(prefix):].strip():
            return tag[len(prefix):].strip()[:40]
    return None


def listing(product: Any) -> dict[str, Any] | None:
    """One in-stock store product as the Shop shows it, or None if it cannot be sold from here.

    Only a product with exactly one variant is listed: the variant is the thing bought, and a
    product with choices needs the store's own page.
    """
    if not isinstance(product, dict):
        return None
    variants = product.get("variants")
    if not isinstance(variants, list) or len(variants) != 1 or not isinstance(variants[0], dict):
        return None
    variant = variants[0]
    variant_id, price = variant.get("id"), _minor(variant.get("price"))
    if type(variant_id) is not int or variant_id <= 0 or variant.get("available") is not True or not price:
        return None
    title = str(product.get("title") or "").strip()
    handle = str(product.get("handle") or "").strip()
    if not title or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,254}", handle):
        return None
    parts = [part.strip() for part in title.split(" – ") if part.strip()]
    tags = [str(tag) for tag in product.get("tags") or [] if isinstance(tag, str)]
    grade = next((part for part in parts[1:] if GRADE_RE.match(part)), None)
    image = None
    images = product.get("images")
    if isinstance(images, list) and images and isinstance(images[0], dict):
        source = str(images[0].get("src") or "")
        if source.startswith(IMAGE_PREFIX) and not re.search(r"[\s\"'<>]", source):
            image = source + ("&" if "?" in source else "?") + "width=360"
    return {
        "variant_id": str(variant_id),
        "handle": handle,
        "name": parts[0][:160],
        "detail": (parts[1] if len(parts) > 1 else "")[:120],
        "game": str(product.get("vendor") or "").strip()[:60],
        "language": _tag(tags, "Language:"),
        "condition": None if grade else _tag(tags, "Condition:"),
        "grade": grade[:20] if grade else None,
        "price_minor": price,
        "image": image,
    }


async def _fetch(store: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=False,
                                 headers={"Accept": "application/json", "User-Agent": "DropRateApp/1"}) as client:
        for page in range(1, MAX_PAGES + 1):
            response = await client.get(f"{store}/products.json", params={"limit": PAGE_SIZE, "page": page})
            if response.status_code != 200:
                raise RuntimeError(f"store answered {response.status_code}")
            products = response.json().get("products")
            if not isinstance(products, list):
                raise RuntimeError("store answer has no product list")
            for product in products:
                item = listing(product)
                if item and item["variant_id"] not in seen:
                    seen.add(item["variant_id"])
                    items.append(item)
            if len(products) < PAGE_SIZE:
                return items
    return items


async def listings(max_age: float) -> list[dict[str, Any]]:
    """The in-stock list, at most ``max_age`` seconds old. Raises 503 if the store cannot be read."""
    store = store_url()
    if store is None:
        raise HTTPException(status_code=503, detail="The shop is not set up yet.")
    async with _lock:
        if _cache["items"] is not None and time.monotonic() - _cache["at"] <= max_age:
            return _cache["items"]
        try:
            items = await _fetch(store)
        except (httpx.HTTPError, RuntimeError, ValueError) as exc:
            log.warning("UI_SHOP_STORE_READ_FAILED type=%s", type(exc).__name__)
            raise HTTPException(status_code=503, detail="The shop can't be reached right now. Try again shortly.") from exc
        _cache.update(at=time.monotonic(), items=items)
        return items


def _require_on() -> None:
    if not enabled():
        raise HTTPException(status_code=404, detail="Not found")


@router.get("/listings")
async def shop_listings(user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict[str, Any]:
    _require_on()
    items = await listings(LIST_MAX_AGE)
    return {"items": items, "total": len(items), "store": store_url()}


class CheckoutRequest(BaseModel):
    variant_ids: list[str] = Field(min_length=1, max_length=BASKET_MAX)


@router.post("/checkout")
async def shop_checkout(payload: CheckoutRequest,
                        user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict[str, Any]:
    """Shopify's own checkout link for a basket whose every item is still in stock."""
    _require_on()
    wanted = list(dict.fromkeys(payload.variant_ids))
    if any(not re.fullmatch(r"[1-9]\d{0,19}", value) for value in wanted):
        raise HTTPException(status_code=422, detail="That basket can't be read. Empty it and add the items again.")
    in_stock = {item["variant_id"]: item for item in await listings(CHECKOUT_MAX_AGE)}
    gone = [value for value in wanted if value not in in_stock]
    if gone:
        raise HTTPException(status_code=409, detail={
            "message": "Some items in your basket have just sold. They have been removed.",
            "unavailable_variant_ids": gone,
        })
    return {
        "checkout_url": f"{store_url()}/cart/" + ",".join(f"{value}:1" for value in wanted),
        "item_count": len(wanted),
        "total_minor": sum(in_stock[value]["price_minor"] for value in wanted),
    }
