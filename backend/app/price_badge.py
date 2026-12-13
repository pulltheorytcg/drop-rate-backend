"""Plan 30/31: the embeddable "UK price from Drop Rate" badge.

Other sites, blogs and forum posts can paste a small badge that shows a card's current UK price
and links to its card page on droprate.co.uk: the legitimate way to earn links automatically.

* ``GET /api/v1/public/badge/{handle}.svg``: the badge picture (an SVG, about 1 KB).
* ``GET /api/v1/public/badge/{handle}``: a plain page with a preview and the code to copy.

The price is the card page's own (the nightly job's ``price_gbp``, from the existing price rule),
read from the page in Shopify and cached for 6 hours. No price evidence, no price: the badge
then says "see UK price". Unknown cards answer 404. Nothing is written anywhere.
"""

from __future__ import annotations

import asyncio
import html
import logging
import os
import re
import time
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, Response

log = logging.getLogger(__name__)

router = APIRouter(tags=["store-boost"])

HANDLE = re.compile(r"[a-z0-9][a-z0-9-]{1,198}[a-z0-9]")
STORE = "https://droprate.co.uk"
APP = "https://app.droprate.co.uk"
SWITCH = "TCG_PRICE_BADGE_ENABLED"
CACHE_SECONDS = 6 * 60 * 60
MISS_SECONDS = 60 * 60
CACHE_MAX = 5000
_cache: dict[str, tuple[float, dict[str, str] | None]] = {}
_gate = asyncio.Semaphore(2)

CARD_QUERY = """
query DropRateBadge($handle: MetaobjectHandleInput!) {
  metaobjectByHandle(handle: $handle) {
    handle
    title: field(key: "display_title") { value }
    price: field(key: "price_gbp") { value }
    checked: field(key: "price_checked") { value }
    noindex: field(key: "noindex") { value }
  }
}
"""


def enabled() -> bool:
    return os.getenv(SWITCH, "true").strip().lower() not in {"0", "false", "no", "off"}


def card_url(handle: str) -> str:
    return f"{STORE}/pages/card/{handle}"


def badge_url(handle: str) -> str:
    return f"{APP}/api/v1/public/badge/{handle}.svg"


def card_from(data: dict[str, Any]) -> dict[str, str] | None:
    node = (data or {}).get("metaobjectByHandle")
    if not node:
        return None

    def value(key: str) -> str:
        return str(((node.get(key) or {}).get("value")) or "").strip()

    price = value("price")
    try:
        shown = f"£{float(price):,.2f}" if price and value("noindex") != "true" and float(price) > 0 else ""
    except ValueError:
        shown = ""
    return {"handle": str(node.get("handle") or ""), "title": value("title") or "This card",
            "price": shown, "checked": value("checked")}


async def lookup(handle: str, settings: Any) -> dict[str, str] | None:
    now = time.monotonic()
    hit = _cache.get(handle)
    if hit and hit[0] > now:
        return hit[1]
    from .shopify_one_off_jobs import shopify_client_for
    async with _gate:
        client = shopify_client_for(settings)
        async with client.session():
            data = await client.graphql(query=CARD_QUERY, variables={"handle": {"type": "card", "handle": handle}})
    card = card_from(data)
    if len(_cache) >= CACHE_MAX:
        _cache.clear()
    _cache[handle] = (now + (CACHE_SECONDS if card else MISS_SECONDS), card)
    return card


def _width(text: str, bold: bool = False) -> int:
    return int(len(text) * (7.2 if bold else 6.4)) + 14


def badge_svg(card: dict[str, str]) -> str:
    left = "UK price · Drop Rate"
    right = card["price"] or "see UK price"
    lw, rw = _width(left), _width(right, bold=True)
    label = html.escape(f"{card['title']}: {right} UK price from Drop Rate", quote=True)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{lw + rw}" height="22" role="img" aria-label="{label}">'
        f"<title>{label}</title>"
        f'<rect width="{lw}" height="22" rx="4" fill="#1f2937"/>'
        f'<rect x="{lw - 4}" width="{rw + 4}" height="22" rx="4" fill="#e11d48"/>'
        f'<rect x="{lw - 4}" width="4" height="22" fill="#e11d48"/>'
        '<g fill="#fff" font-family="Verdana,DejaVu Sans,Arial,sans-serif" font-size="11">'
        f'<text x="7" y="15">{html.escape(left)}</text>'
        f'<text x="{lw + 7}" y="15" font-weight="bold">{html.escape(right)}</text>'
        "</g></svg>"
    )


def snippet(card: dict[str, str]) -> str:
    alt = html.escape(f"{card['title']} UK price from Drop Rate", quote=True)
    return (f'<a href="{card_url(card["handle"])}" title="{alt}">'
            f'<img src="{badge_url(card["handle"])}" alt="{alt}" height="22"></a>')


def maker_page(card: dict[str, str]) -> str:
    code = snippet(card)
    forum = f"[url={card_url(card['handle'])}][img]{badge_url(card['handle'])}[/img][/url]"
    title = html.escape(card["title"])
    return f"""<!doctype html>
<html lang="en-GB"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<link rel="canonical" href="{card_url(card['handle'])}">
<title>Price badge for {title} | Drop Rate</title>
</head><body>
<h1>Show {title}'s UK price on your site</h1>
<p>Paste this badge into your blog, shop or forum post. It shows the card's current UK price from
<a href="{STORE}">Drop Rate</a> and updates by itself.</p>
<p>{code}</p>
<h2>For websites and blogs (HTML)</h2>
<p>Select the code below and copy it.</p>
<textarea rows="4" cols="70" readonly>{html.escape(code)}</textarea>
<h2>For forums (BBCode)</h2>
<textarea rows="2" cols="70" readonly>{html.escape(forum)}</textarea>
<p><a href="{card_url(card['handle'])}">Back to {title}</a></p>
</body></html>"""


async def _card(handle: str, request: Request) -> tuple[dict[str, str] | None, int]:
    clean = (handle or "").strip().lower()
    if not enabled() or not HANDLE.fullmatch(clean):
        return None, 404
    try:
        card = await lookup(clean, request.app.state.settings)
    except Exception as exc:  # noqa: BLE001 - a badge never breaks a page; it just isn't shown
        log.warning("PRICE_BADGE_LOOKUP_FAILED type=%s", type(exc).__name__)
        return None, 503
    return card, (200 if card else 404)


@router.get("/api/v1/public/badge/{handle}.svg", include_in_schema=False)
async def badge(handle: str, request: Request) -> Response:
    card, status = await _card(handle, request)
    if not card:
        return Response(status_code=status, headers={"Cache-Control": "public, max-age=600"})
    return Response(badge_svg(card), media_type="image/svg+xml", headers={
        "Cache-Control": "public, max-age=21600",
        "Access-Control-Allow-Origin": "*",
        "X-Content-Type-Options": "nosniff"})


@router.get("/api/v1/public/badge/{handle}", include_in_schema=False)
async def badge_maker(handle: str, request: Request) -> Response:
    card, status = await _card(handle, request)
    if not card:
        return HTMLResponse("<!doctype html><title>Not found</title><p>No such card.</p>", status_code=status)
    return HTMLResponse(maker_page(card), headers={"Cache-Control": "public, max-age=3600"})
