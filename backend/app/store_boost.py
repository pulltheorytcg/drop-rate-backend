"""Plan 31: the store's automated features, served to droprate.co.uk by this API.

The live Shopify theme carries one hook (section "Drop Rate store boost" plus hidden slots on the
card and set pages) that loads ``/assets/store/boost.js`` from this app. Everything the hook shows
comes from here, so the features change without a theme publish.

First feature: "Want this card". A shopper's press is stored as one row per card, per visitor, per
day (tcg.store_card_wants). The visitor is a keyed hash of the connection and the day: no email,
no IP, no cookie. The counts feed the wanted list that is shown to sellers (Plan 31, engine 2).
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
from datetime import date
from typing import Any

import asyncpg
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .owner_login import _client_network_identity

router = APIRouter(tags=["store-boost"])
logger = logging.getLogger(__name__)

CARD_HANDLE = re.compile(r"[a-z0-9][a-z0-9-]{1,198}[a-z0-9]")
STORE_ORIGINS = frozenset({
    "https://droprate.co.uk",
    "https://www.droprate.co.uk",
})
UNAVAILABLE = "Temporarily unavailable. Please try again shortly."


SWITCH = "TCG_STORE_BOOST_ENABLED"


def boost_enabled() -> bool:
    """The one off switch for everything boost.js shows (on unless set to false)."""
    return os.getenv(SWITCH, "true").strip().lower() not in {"0", "false", "no", "off"}


def allowed_origin(request: Request) -> str | None:
    """The store origin to echo back, or None (the browser then refuses to share the answer)."""
    origin = (request.headers.get("origin") or "").strip()
    if origin in STORE_ORIGINS:
        return origin
    shop = (getattr(request.app.state.settings, "shopify_shop_domain", None) or "").strip()
    if shop and origin == f"https://{shop}":
        return origin
    return None


def cors_headers(request: Request) -> dict[str, str]:
    origin = allowed_origin(request)
    if origin is None:
        return {}
    return {
        "Access-Control-Allow-Origin": origin,
        "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type",
        "Access-Control-Max-Age": "86400",
        "Vary": "Origin",
    }


def visitor_key(secret: str, network: str, user_agent: str, day: date) -> str:
    """One visitor for one day: the same connection counts once a day and is not linkable across days."""
    message = f"store-want|{day.isoformat()}|{network}|{user_agent[:300]}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def want_secret(request: Request) -> str | None:
    settings = request.app.state.settings
    return (getattr(settings, "shopify_client_secret", None)
            or getattr(settings, "automation_command_secret", None))


def clean_handle(value: str) -> str:
    handle = (value or "").strip().lower()
    if not CARD_HANDLE.fullmatch(handle):
        raise HTTPException(status_code=422, detail="Unknown card")
    return handle


class CardWant(BaseModel):
    card: str = Field(min_length=3, max_length=200)
    # Bots tend to fill hidden fields: answered the same, nothing written.
    website: str = Field(default="", max_length=200)


@router.api_route("/api/v1/public/store/want", methods=["OPTIONS"], include_in_schema=False)
@router.api_route("/api/v1/public/store/card/{handle}", methods=["OPTIONS"], include_in_schema=False)
async def store_preflight(request: Request) -> Response:
    return Response(status_code=204, headers=cors_headers(request))


@router.api_route("/api/v1/public/store/config", methods=["OPTIONS"], include_in_schema=False)
async def store_config_preflight(request: Request) -> Response:
    return Response(status_code=204, headers=cors_headers(request))


@router.get("/api/v1/public/store/config")
async def store_config(request: Request) -> JSONResponse:
    """What boost.js may show. With the switch off it shows nothing and the store is unchanged."""
    from .price_badge import enabled as badge_enabled
    on = boost_enabled()
    return JSONResponse({"enabled": on, "features": {"want": on, "postage": on, "badge": on and badge_enabled()}},
                        headers=cors_headers(request))


@router.post("/api/v1/public/store/want")
async def want_card(payload: CardWant, request: Request) -> JSONResponse:
    handle = clean_handle(payload.card)
    headers = cors_headers(request)
    if not boost_enabled():
        return JSONResponse({"detail": "Switched off"}, status_code=404, headers=headers)
    if payload.website.strip():
        return JSONResponse({"status": "recorded", "wants": None}, headers=headers)
    secret = want_secret(request)
    if not secret:
        return JSONResponse({"detail": UNAVAILABLE}, status_code=503, headers=headers)
    key = visitor_key(secret, _client_network_identity(request),
                      request.headers.get("user-agent") or "", date.today())
    try:
        async with request.app.state.db_pool.acquire() as connection:
            wants = await connection.fetchval(
                "select tcg_private.record_store_card_want($1, $2)", handle, key)
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError) as exc:
        logger.warning("Store want unavailable: %s", type(exc).__name__)
        return JSONResponse({"detail": UNAVAILABLE}, status_code=503, headers=headers)
    return JSONResponse({"status": "recorded", "wants": int(wants or 0)}, headers=headers)


# Crawlers run page scripts too; their loads are not buyers looking at a card.
BOT_AGENT = re.compile(r"bot|crawl|spider|slurp|lighthouse|headless|inspectiontool|preview|monitor|python|curl|wget",
                       re.IGNORECASE)


async def record_view(connection: Any, request: Request, handle: str) -> None:
    """Plan 31 wanted list: a card page loaded by a browser counts as one view per visitor per day.

    Same privacy as wants (a daily keyed hash, nothing personal). Only from the store's own pages, never
    from a crawler, and never at the cost of the answer: a failure here is logged and ignored."""
    agent = request.headers.get("user-agent") or ""
    secret = want_secret(request)
    if not secret or allowed_origin(request) is None or not agent or BOT_AGENT.search(agent):
        return
    key = visitor_key(secret, _client_network_identity(request), agent, date.today())
    try:
        await connection.execute("select tcg_private.record_store_card_view($1, $2)", handle, key)
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError) as exc:
        logger.warning("Store card view not recorded: %s", type(exc).__name__)


@router.get("/api/v1/public/store/card/{handle}")
async def card_context(handle: str, request: Request) -> JSONResponse:
    clean = clean_handle(handle)
    headers = cors_headers(request)
    try:
        async with request.app.state.db_pool.acquire() as connection:
            wants = await connection.fetchval(
                "select tcg_private.store_card_want_count($1)", clean)
            await record_view(connection, request, clean)
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError) as exc:
        logger.warning("Store card context unavailable: %s", type(exc).__name__)
        return JSONResponse({"detail": UNAVAILABLE}, status_code=503, headers=headers)
    return JSONResponse({"card": clean, "wants": int(wants or 0)}, headers=headers)
