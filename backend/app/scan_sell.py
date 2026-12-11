"""Plan 27 (Fable approved 11 Dec 2026): "Sell for £X" on the phone scanner's result tile. Server side.

The seller's tap on the tile adds the card and puts it on sale through the existing routes (scanner intake, then
POST /api/v1/owner/inventory/{id}/sell with origin "SCAN_SELL"). Nothing about selling rules, money, ownership,
allocation, prices, listing text or pictures changes. This module only answers, read only, whether the tile may
offer that one tap, and keeps a small trail so every listing made this way can be traced to its scan.

POST /api/v1/owner/scan-sell/ready  {run_id, catalogue_id, version_tapped}
    offer:
      SELL      one tap may sell: the price comes from the owner's one-price rule and is on the button
      VERSIONS  show the version tiles first; the tile tap replaces the Sell tap (printing not certain enough)
      ADD_ONLY  Add only, no Sell (graded slab, Korean, the silent paid-answer check flagged the answer)
      OFF       the switch is off for this account
    missing:  facts the tile asks for inline before Sell (price, finish, language), never a founder queue
    picture:  READY, or NONE ("Sell when ready": the card goes on sale and lists once Drop Rate adds the picture)

Printing-level confidence (Fable, 11 Dec): Sell is offered directly only when the card has a single printing, the
seller tapped a version tile, or both readers agree on the printing (the free reader's live answer is the paid
reader's first card). Otherwise the version tiles come first. If R6 (the silent paid-answer check) flagged the
answer: Add and version tiles, never Sell.

POST /api/v1/owner/scan-sell/events  the tile's trail: OFFERED, TAPPED, UNDONE, LIVE, STOPPED, FAILED
GET  /api/v1/founder/scan-sell/report  how often Sell was offered, tapped, undone, stopped within a minute,
     and the seconds from scan to live

Behind TCG_SCAN_SELL_ENABLED (default off), for founders and the owners in TCG_SCAN_SELL_OWNER_IDS.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from .access_control import require_owner_portal_request, require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .language import clean_language
from .settings import get_settings

log = logging.getLogger(__name__)

GRACE_SECONDS = 10
CONDITION_DEFAULT = "Near Mint"
KOREAN = "korean"
KNOWN_FINISHES = {"normal", "holofoil", "reverse holofoil", "foil"}
EVENTS = ("OFFERED", "TAPPED", "UNDONE", "LIVE", "STOPPED", "FAILED")

PRODUCT_SQL = """
select p.id, p.product_type, p.game, p.name, p.set_name, p.card_number, p.variant, p.language,
       (select count(*) from tcg.catalogue_products o
         where o.product_type='CARD' and o.game=p.game
           and nullif(upper(btrim(o.card_number)),'')=upper(btrim(p.card_number))
           and lower(btrim(o.name))=lower(btrim(p.name)))::int as printings
  from tcg.catalogue_products p where p.id=$1
"""

RUN_SQL = """
select r.id, r.top_catalogue_id, r.ai_observation->>'object_type' as object_type,
       r.provider_evidence->'free_reader_live' as free_live,
       coalesce(r.provider_evidence->'free_reader_shadow'->'paid_check',
                r.provider_evidence->'paid_check') as paid_check
  from tcg.recognition_runs r where r.id=$1 and r.owner_id=$2
"""

PICTURE_SQL = """
select exists(select 1 from tcg.media_assets
 where catalogue_id=$1 and scope='CANONICAL_CARD' and side='FRONT'
   and rights_tier='STOREFRONT_ALLOWED' and source_status='ACTIVE' and revoked_at is null
   and approval_status<>'REJECTED'
   and lower(btrim(coalesce(media_language,'')))=lower(btrim($2))
   and lower(btrim(coalesce(media_variant,'')))=lower(btrim($3)))
"""

EVENT_SQL = """insert into tcg.scan_sell_events(owner_id,run_id,inventory_id,event,seconds,price_minor,offer,created_by_user_id)
values($1,$2,$3,$4,$5,$6,$7,$8)"""

REPORT_SQL = """
with e as (select * from tcg.scan_sell_events where created_at >= now() - make_interval(hours => $1))
select
  count(distinct run_id) filter (where event='OFFERED')::int as offered,
  count(distinct run_id) filter (where event='TAPPED')::int as tapped,
  count(distinct run_id) filter (where event='UNDONE')::int as undone,
  count(distinct run_id) filter (where event='LIVE')::int as live,
  count(distinct run_id) filter (where event='FAILED')::int as failed,
  (select count(distinct s.run_id)::int from e s join e l on l.run_id=s.run_id and l.event='LIVE'
    where s.event='STOPPED' and s.created_at <= l.created_at + interval '1 minute') as stopped_within_a_minute,
  percentile_cont(0.5) within group (order by seconds) filter (where event='LIVE') as median_seconds_scan_to_live,
  percentile_cont(0.9) within group (order by seconds) filter (where event='LIVE') as p90_seconds_scan_to_live
from e
"""


def allowed_owner(settings: Any, owner_id: Any, founder: bool) -> bool:
    if not getattr(settings, "scan_sell_enabled", False):
        return False
    if founder:
        return True
    listed = {str(o).lower() for o in (getattr(settings, "scan_sell_owner_ids", ()) or ())}
    return str(owner_id).lower() in listed


def _flagged(paid_check: Any) -> bool:
    if isinstance(paid_check, str):
        try:
            paid_check = json.loads(paid_check)
        except ValueError:
            return False
    return isinstance(paid_check, dict) and bool(paid_check.get("flag"))


def _readers_agree(run: dict, catalogue_id: Any) -> bool:
    live = run.get("free_live")
    if isinstance(live, str):
        try:
            live = json.loads(live)
        except ValueError:
            live = None
    if not isinstance(live, dict) or not live.get("used"):
        return False
    return str(live.get("candidate_id")) == str(catalogue_id) == str(run.get("top_catalogue_id"))


def decide(product: dict | None, run: dict | None, *, version_tapped: bool, price_minor: int | None,
           price_label: str | None, picture: bool) -> dict[str, Any]:
    """The tile's offer for one scanned card. Pure: everything it needs is passed in."""
    answer: dict[str, Any] = {"offer": "ADD_ONLY", "reasons": [], "missing": [], "price_minor": None,
                              "price_label": None, "condition": CONDITION_DEFAULT,
                              "picture": "READY" if picture else "NONE", "grace_seconds": GRACE_SECONDS}
    if product is None or run is None:
        answer["reasons"].append("NOT_FOUND")
        return answer
    if product.get("product_type") != "CARD":
        answer["reasons"].append("NOT_A_CARD")
        return answer
    if str(run.get("object_type") or "").upper() == "GRADED_CARD":
        answer["reasons"].append("GRADED_SLAB")         # slabs: Sunny's choice in the status page, Part 4b
        return answer
    if (clean_language(product.get("language")) or "").casefold() == KOREAN:
        answer["reasons"].append("KOREAN")              # owner rule 7 Dec: kept, never sold
        return answer
    if _flagged(run.get("paid_check")):
        answer["reasons"].append("PAID_CHECK_FLAGGED")  # R6: Add and version tiles, never Sell
        return answer
    single = int(product.get("printings") or 0) <= 1
    agree = _readers_agree(run, product.get("id"))
    if not (single or version_tapped or agree):
        answer["offer"] = "VERSIONS"
        answer["reasons"].append("PRINTING_NOT_CERTAIN")
        return answer
    answer["reasons"].append("SINGLE_PRINTING" if single else "VERSION_TAPPED" if version_tapped else "READERS_AGREE")
    if str(product.get("variant") or "").strip().casefold() not in KNOWN_FINISHES:
        answer["missing"].append("finish")
    if not clean_language(product.get("language")):
        answer["missing"].append("language")
    if isinstance(price_minor, int) and price_minor >= 100 and "finish" not in answer["missing"]:
        answer["price_minor"], answer["price_label"] = price_minor, price_label
    else:
        answer["missing"].append("price")
    answer["offer"] = "SELL"
    return answer


async def _price(connection, product: dict, owner_id: Any) -> tuple[int | None, str | None]:
    """The value the Sell sheet would pre-fill for a Near Mint copy of this card (the one-price rule)."""
    from .inventory_reference_values import add_shared_reference_values  # noqa: PLC0415
    item = {"id": None, "owner_id": owner_id, "catalogue_id": product["id"], "product_type": "CARD",
            "variant": product.get("variant"), "language": product.get("language"),
            "catalogue_language": product.get("language"), "condition": CONDITION_DEFAULT,
            "grading_company": None, "grade": None, "seal_status": None, "name": product.get("name"),
            "set_name": product.get("set_name"), "card_number": product.get("card_number")}
    try:
        await add_shared_reference_values(connection, [item])
    except Exception as exc:  # noqa: BLE001 - no price shown, the seller types one
        log.warning("SCAN_SELL_PRICE_FAILED catalogue_id=%s type=%s", product.get("id"), type(exc).__name__)
        return None, None
    value = item.get("market_value_minor")
    label = (item.get("reference_value") or {}).get("label") if isinstance(item.get("reference_value"), dict) else None
    return (int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None), label


class ReadyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: UUID
    catalogue_id: UUID
    version_tapped: bool = False


class SellEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: UUID
    event: Literal["OFFERED", "TAPPED", "UNDONE", "LIVE", "STOPPED", "FAILED"]
    inventory_id: UUID | None = None
    seconds: int | None = Field(default=None, ge=0, le=3600)
    price_minor: int | None = Field(default=None, ge=0, le=100_000_000)
    offer: Literal["SELL", "VERSIONS", "ADD_ONLY"] | None = None


router = APIRouter(tags=["scan-sell"])


@router.post("/api/v1/owner/scan-sell/ready")
async def ready(payload: ReadyRequest, request: Request,
                user: Annotated[AuthenticatedUser, Depends(require_user)],
                access: Annotated[dict, Depends(require_owner_portal_request)]) -> dict[str, Any]:
    from .access_control import is_founder  # noqa: PLC0415
    settings = get_settings()
    owner_id = access["owner_id"]
    if not allowed_owner(settings, owner_id, is_founder(access)):
        return {"offer": "OFF", "reasons": ["SWITCHED_OFF"], "missing": [], "grace_seconds": GRACE_SECONDS}
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        product_row = await connection.fetchrow(PRODUCT_SQL, payload.catalogue_id)
        run_row = await connection.fetchrow(RUN_SQL, payload.run_id, owner_id)
        product = dict(product_row) if product_row else None
        price_minor = price_label = None
        picture = False
        if product is not None and product.get("product_type") == "CARD":
            price_minor, price_label = await _price(connection, product, owner_id)
            language = clean_language(product.get("language")) or ""
            picture = bool(await connection.fetchval(PICTURE_SQL, product["id"], language,
                                                     str(product.get("variant") or "")))
    return decide(product, dict(run_row) if run_row else None, version_tapped=payload.version_tapped,
                  price_minor=price_minor, price_label=price_label, picture=picture)


@router.post("/api/v1/owner/scan-sell/events", status_code=202)
async def record_event(payload: SellEvent, request: Request,
                       user: Annotated[AuthenticatedUser, Depends(require_user)],
                       access: Annotated[dict, Depends(require_owner_portal_request)]) -> dict[str, Any]:
    """One step of the tile's trail. Never blocks selling: the tile ignores failures."""
    async with user_connection(request.app.state.db_pool, user.user_id,
                               getattr(request.state, "request_id", None) or f"scan-sell:{uuid4()}") as connection:
        await connection.execute(EVENT_SQL, access["owner_id"], payload.run_id, payload.inventory_id, payload.event,
                                 payload.seconds, payload.price_minor, payload.offer, user.user_id)
    return {"kept": 1}


@router.get("/api/v1/founder/scan-sell/report", dependencies=[Depends(require_platform_admin_request)])
async def report(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)],
                 hours: int = Query(default=168, ge=1, le=2160)) -> dict[str, Any]:
    """How "Sell for £X" is used: offered, tapped, undone, stopped within a minute, seconds from scan to live."""
    async with user_connection(request.app.state.db_pool, user.user_id,
                               getattr(request.state, "request_id", None) or f"scan-sell-report:{uuid4()}") as connection:
        await require_platform_admin(connection)
        row = await connection.fetchrow(REPORT_SQL, hours)
    return {"hours": hours, "at": datetime.now(timezone.utc).isoformat(), **(dict(row) if row else {})}
