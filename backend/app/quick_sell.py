"""One-tap selling for the owner portal: Add and sell, Sell, Stop.

The owner portal used to need a four-step form, a founder review and a
separate "Check & sync to Shopify" press. ``POST /sell`` does it in one
request and answers in plain words:

* ``LIVE``             listed on Shopify; when the backend eBay channel is on
                       it is also listed on eBay (``ebay_status``)
* ``QUEUED``           approved; Shopify publishing will pick it up
* ``CHECKING``         a person must confirm the exact printing first
* ``SEND_TO_DROP_RATE``the seller chose Drop Rate to post it; live on arrival
* ``BLOCKED``          cannot sell yet, with the reasons

Rules (deterministic, server side):

* Identity (CLAUDE.md section 9). The card can go live without Drop Rate
  checking it only if it is already identity-confirmed, the founder (platform
  administrator selling their own stock) confirms it, or the seller confirmed
  this exact card on the scan screen, the scan has no alt-art / printing
  ambiguity flag, and both its Store Price and known market values are under
  ``SELLER_CONFIRMATION_LIMIT_MINOR`` (owner decisions 28 Nov: £50, and the
  seller's on-screen confirmation counts whatever the scanner's verdict).
  Everything else waits in INSPECTION as "Checking version".
* Who posts it. A seller who posts it themselves gets an owner-scoped
  dispatch location so a sale can be recorded against an exact place; a
  seller who sends it to Drop Rate waits until it is received.
* Raw cards must be Near Mint to publish today, a price of at least £1 and a
  language are required, and graded cards are reviewed by Drop Rate. A card
  with no language recorded is asked for it on the Sell sheet (``needs:
  "language"`` with the choices); the answer is saved with the sale. Korean is
  a choice so that it can be refused in plain words: kept, never sold.

Publication still runs every existing Shopify gate and database check; this
module never bypasses them.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from typing import Annotated, Any, Literal
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field

from .access_control import is_founder, require_owner_portal_request
from .auth import AuthenticatedUser, require_user
from .channel_sync_wakeup import request_shopify_sync
from .db import user_connection
from .ebay_sales import EbayListRequest, publish_inventory_to_ebay
from .inventory_reference_values import add_shared_reference_values
from .inventory_sale_intent import change_inventory_sale_intent
from .korean_collection import KOREAN_KEEP_NOT_SELL, is_korean
from .language import clean_language
from .owner_inventory import ACTIVE, CARD_CONDITIONS, DETAIL_SQL
from .postage_profiles import DEFAULT_SHIPPING_PROFILES, ensure_standard_profile  # noqa: F401
from .schemas import InventorySaleIntentChange
from .seller_inventory_policy import ebay_listing_scope_blocker
from .settings import get_settings
from .shopify_pipeline import publish_inventory_to_shopify
from .stock_listing_image import ensure_stock_image, stock_picture_outlook
from .unlinked_items import CHECK_REASON as UNLINKED_CHECK_REASON, is_unlinked

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/owner/inventory", tags=["owner-quick-sell"])

SELLER_CONFIRMATION_LIMIT_MINOR = 5_000
SELLER_BASIS_UNDER_LIMIT = "SELLER_CONFIRMED_UNDER_LIMIT"
# Plan 18 WP-A, owner decision 29 Nov 2026 ("Auto approve all"): a seller's
# listing goes on sale with no Drop Rate check, including cards worth £50 or
# more and graded slabs. This reverses plan 16 WP-B's £50 check and overrides
# CLAUDE.md §9 for seller listings, by the owner's decision. The basis below
# records that the listing rests on the seller's own confirmation at any value.
# Set TCG_SELLER_LISTING_CHECK_ENABLED=true to bring the £50/graded/ambiguity
# checks back without a code change.
SELLER_BASIS_AUTO = "SELLER_CONFIRMED_AUTO_APPROVED"


def seller_listing_check_enabled() -> bool:
    return os.getenv("TCG_SELLER_LISTING_CHECK_ENABLED", "false").strip().lower() == "true"

# Seller actions in tcg.recognition_feedback that mean "this is my card".
SELLER_CONFIRMATION_OUTCOMES = {"CONFIRMED_TOP", "CORRECTED_TO_CANDIDATE", "CORRECTED_BY_SEARCH"}

# The card the seller confirmed on the scan and the card saved now are the same
# card (same game, card number and name) even though their catalogue ids
# differ. That happens when the seller later picks the finish (Normal / Holo /
# Reverse): the finish pick moves the copy to the catalogue entry for that
# finish. A different card number or name is still a mismatch.
SAME_CARD_SQL = """
select exists(
  select 1
    from tcg.catalogue_products scanned
    join tcg.catalogue_products saved on saved.id=$2
   where scanned.id=$1
     and scanned.product_type='CARD' and saved.product_type='CARD'
     and scanned.game=saved.game
     and nullif(upper(btrim(scanned.card_number)),'') = upper(btrim(saved.card_number))
     and nullif(lower(btrim(scanned.name)),'') = lower(btrim(saved.name)))
"""
# Scanner flags meaning the card may be a different print of the same card
# (alt art, parallel, unmapped competing printing, or two storage-catalogue
# printings sharing a collector number): these always go to a person.
PRINTING_AMBIGUITY_FLAGS = {"ART_TREATMENT_CONFLICT", "PROVIDER_PRINTING_AMBIGUITY", "UNMAPPED_PROVIDER_CHALLENGER",
                            "STORAGE_REFERENCE_AMBIGUOUS_PRINTING"}
PUBLISHABLE_RAW_CONDITION = "Near Mint"
SELLER_DISPATCH_CODE = "SELLER-DISPATCH"
LIVE_STATUSES = {"PUBLISHED", "PUBLISHED_TO_POOL", "ALREADY_LINKED"}


class SellRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(ge=1, strict=True)
    store_price_minor: int = Field(ge=100, le=100_000_000, strict=True)
    condition: str | None = Field(default=None, max_length=80)
    who_posts: Literal["SELF", "DROP_RATE"] = "SELF"
    storage_location_id: UUID | None = None
    # Plan 27: "SCAN_SELL" when the scanner tile's one tap made this sale, so the listing can be traced to its
    # scan (the scan's run id is already in source_record.recognition_run_id). Changes no rule.
    origin: Literal["SCAN_SELL"] | None = None
    # 12 Dec 2026 (language_check.py, TCG_LANGUAGE_CHECK_ENABLED, off): the seller confirms the recorded language
    # when our scan read a Pokemon card as the other of English/Japanese. Ignored while the check is off.
    language_confirmed: bool | None = None
    # 14 Dec 2026: the language the seller tapped on the Sell sheet. Used only when the card has no language
    # recorded; a recorded language is never overwritten from here.
    language: str | None = Field(default=None, max_length=40)


class StopRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(ge=1, strict=True)


def _is_founder(access: dict[str, Any]) -> bool:
    return is_founder(access)


def _at_or_over_limit(item: dict[str, Any], price_minor: int) -> bool:
    values = [price_minor, item.get("market_value_minor"), item.get("recommended_retail_minor"),
              *(item.get(SCREEN_VALUES_KEY) or [])]
    return any(value is not None and int(value) >= SELLER_CONFIRMATION_LIMIT_MINOR for value in values)


# Values the seller is shown for this card, resolved the same way the
# collection screen does (Cardmarket guide, UK sold, UK asking average, or the
# labelled near-mint catalogue guide). Plan 16 WP-B3, owner decision 29 Nov
# 2026: the £50 check uses them; with no value known at all the seller's
# confirmation still stands (revisit once pricing coverage improves).
SCREEN_VALUES_KEY = "screen_values_minor"


async def screen_values(connection: Any, item: dict[str, Any]) -> list[int]:
    """The values the seller sees for ``item``; never written back to inventory."""

    shown = dict(item)
    shown.pop("reference_value", None)
    shown.pop("catalogue_reference", None)
    await add_shared_reference_values(connection, [shown])
    values = [shown.get("market_value_minor"), shown.get("recommended_retail_minor")]
    guide = shown.get("catalogue_reference")
    if isinstance(guide, dict):
        values.append(guide.get("market_value_minor"))
    return [int(value) for value in values if isinstance(value, (int, float)) and not isinstance(value, bool)]


def seller_only_identity(source_record: Any) -> bool:
    """True when the card's identity rests only on the seller's under-£50 confirmation."""

    if isinstance(source_record, str):
        try:
            source_record = json.loads(source_record)
        except ValueError:
            return False
    quick = source_record.get("quick_sell") if isinstance(source_record, dict) else None
    return isinstance(quick, dict) and quick.get("identity_basis") == SELLER_BASIS_UNDER_LIMIT


# 14 Dec 2026: a card with no language recorded used to be refused ("Add the card's language.") with nowhere on
# the Sell sheet to add it. The sheet now asks, as the scan tile does ("Which language?" chips), and the sale
# carries on with the answer. The choices are the languages this game's catalogue cards are held in, in this
# order, with Korean always last: a Korean card must be nameable so that it is refused in plain words
# (korean_collection: kept, never sold) and never sold under another language. Review fix, same day: the
# question is asked only when the catalogue card has no language either; a known catalogue language is used
# as it is, so a listing can never say one language on a product of another.
ASK_LANGUAGE = "Which language?"
SELL_LANGUAGE_ORDER = ("English", "Japanese", "Chinese", "French", "German", "Italian", "Spanish", "Portuguese")
SELL_LANGUAGE_DEFAULT = ("English", "Japanese")
KOREAN_LABEL = "Korean"
GAME_LANGUAGES_SQL = """
select distinct btrim(language) as language from tcg.catalogue_products
 where product_type='CARD' and game=$1 and nullif(btrim(language),'') is not null
 limit 40
"""


def _known_language(value: Any) -> str | None:
    language = clean_language(value)
    return None if not language or language.casefold() == "unknown" else language


def language_missing(item: dict[str, Any]) -> bool:
    return _known_language(item.get("language")) is None


async def sell_languages(connection: Any, game: Any) -> list[str]:
    """The language chips for a card of ``game``: known languages only, Korean last."""

    held = {clean_language(row["language"]) for row in await connection.fetch(GAME_LANGUAGES_SQL, game)}
    offered = [language for language in SELL_LANGUAGE_ORDER if language in held] or list(SELL_LANGUAGE_DEFAULT)
    return [*offered, KOREAN_LABEL]


async def language_for_sale(connection: Any, item: dict[str, Any], chosen: str | None) -> str:
    """The language to record for a card that has none. Raises to ask or to refuse.

    The catalogue card's own language wins (as on the scan tile, ``scan_sell.picture_at_sell``): a copy
    marked blank or "Unknown" on a printing whose language is known is that language, without asking, and
    the seller's tap can never put another language on that printing. The seller is asked only when the
    catalogue card has no language either.
    """

    printed = _known_language(item.get("catalogue_language"))
    if printed is not None:
        if is_korean(printed):
            raise HTTPException(status_code=409, detail=KOREAN_KEEP_NOT_SELL)
        return printed
    wanted = clean_language(chosen)
    if is_korean(wanted):
        # Nothing is written: the card stays in the collection exactly as it was.
        raise HTTPException(status_code=409, detail=KOREAN_KEEP_NOT_SELL)
    languages = await sell_languages(connection, item.get("game"))
    match = next((language for language in languages if wanted and language.casefold() == wanted.casefold()), None)
    if match is None:
        raise HTTPException(422, {"state": "BLOCKED", "reasons": [ASK_LANGUAGE], "needs": "language",
                                  "languages": languages})
    return match


def _graded(item: dict[str, Any]) -> bool:
    return bool((item.get("grading_company") or "").strip() or (item.get("grade") or "").strip())


def sell_blockers(item: dict[str, Any], *, condition: str | None, price_minor: int) -> list[str]:
    """Plain-language reasons a card cannot be listed at all right now."""

    reasons: list[str] = []
    if item.get("product_type") != "CARD":
        reasons.append("One-tap selling is for single cards. Use the full listing form for this item.")
        return reasons
    if price_minor < 100:
        reasons.append("Set a price of at least £1.")
    if language_missing(item):
        reasons.append("Add the card's language.")
    if not _graded(item):
        if not condition:
            reasons.append("Choose the card's condition.")
        elif condition not in CARD_CONDITIONS:
            reasons.append("Choose a valid card condition.")
        elif condition != PUBLISHABLE_RAW_CONDITION:
            reasons.append("Only Near Mint raw cards can be listed right now.")
    return reasons


def identity_decision(
    item: dict[str, Any],
    *,
    founder: bool,
    run: dict[str, Any] | None,
    feedback: dict[str, Any] | None,
    price_minor: int,
    prior_basis: str | None = None,
    scan_same_card: bool = False,
) -> tuple[str, str | None]:
    """Return (basis, reason_to_check). ``reason_to_check`` set means CHECKING.

    ``scan_same_card`` is True when the scan's confirmed card and the saved
    card differ only by finish or printing (same game, number and name; see
    ``SAME_CARD_SQL``). With the seller check off that counts as a match.

    ``prior_basis`` is the identity basis recorded by the last one-tap sale.
    A card whose identity rests only on the seller's own under-£50
    confirmation is not "already confirmed" for a £50+ listing: otherwise a
    seller could sell at £49, stop, and sell again at any price unchecked.
    """

    checks = seller_listing_check_enabled()
    if item.get("identity_ready") is True:
        seller_only = prior_basis == SELLER_BASIS_UNDER_LIMIT
        if founder or not checks or not seller_only or not _at_or_over_limit(item, price_minor):
            return "ALREADY_CONFIRMED", None
        return "", "Cards worth £50 or more are checked by Drop Rate before they go on sale."
    if founder:
        return "FOUNDER_CONFIRMED", None
    if is_unlinked(item):
        # Hand-entered from a slab label: nobody has checked which printing
        # it is (CLAUDE.md §9), so Drop Rate links it before it is sold.
        return "", UNLINKED_CHECK_REASON
    if not checks:
        # Auto approve all. The one thing still sent to a person is a scan the
        # seller confirmed as a *different* card than the one saved: that is a
        # mismatch in the record, not a judgement call about value.
        # A finish or printing the seller picked for the same card is not a
        # mismatch: picking the finish legitimately changes the catalogue id.
        if run is not None and feedback is not None and (
                feedback.get("outcome") not in SELLER_CONFIRMATION_OUTCOMES
                or (str(feedback.get("selected_catalogue_id")) != str(item.get("catalogue_id"))
                    and not scan_same_card)):
            return "", "The scan and the saved card do not match, so Drop Rate will confirm which card this is."
        over = _graded(item) or _at_or_over_limit(item, price_minor)
        return (SELLER_BASIS_AUTO if over else SELLER_BASIS_UNDER_LIMIT), None
    if _graded(item):
        return "", "Drop Rate checks graded cards before they go on sale."
    if _at_or_over_limit(item, price_minor):
        return "", "Cards worth £50 or more are checked by Drop Rate before they go on sale."
    if run is None or feedback is None:
        return "", "Drop Rate will confirm the exact version of this card first."
    if (feedback.get("outcome") not in SELLER_CONFIRMATION_OUTCOMES
            or str(feedback.get("selected_catalogue_id")) != str(item.get("catalogue_id"))):
        return "", "Drop Rate will confirm the exact version of this card first."
    flags = run.get("risk_flags")
    if isinstance(flags, str):
        try:
            flags = json.loads(flags)
        except ValueError:
            flags = [flags]
    if not isinstance(flags, list):
        flags = [flags] if flags else []
    if any(str(flag) in PRINTING_AMBIGUITY_FLAGS for flag in flags):
        return "", "The scan could be an alternate art or a different printing, so Drop Rate will confirm the version."
    # Owner decision 28 Nov 2026: under £50, the seller confirming the match
    # on screen counts as the identity check, whatever the scanner's verdict.
    return SELLER_BASIS_UNDER_LIMIT, None


def _error_location(exc: BaseException) -> str:
    """File, function and line where ``exc`` was raised (no message text)."""

    trace = exc.__traceback__
    while trace is not None and trace.tb_next is not None:
        trace = trace.tb_next
    if trace is None:
        return "unknown"
    code = trace.tb_frame.f_code
    filename = code.co_filename.replace("\\", "/").rsplit("/", 1)[-1]
    return f"{filename}:{code.co_name}:{trace.tb_lineno}"


# A copy whose archived link belongs to a pooled (shared) listing is put back
# on that listing by publish_inventory_to_shopify (shopify_pool_rejoin.py,
# 3 Dec 2026). When it cannot be yet, the refusal carries our own
# seller-facing reason (``detail.seller_reason``), shown as it is.
# Stock-picture states that the background Shopify pass can still resolve.
PICTURE_STILL_COMING = {"PREPARING", "FAILED"}


# 14 Dec 2026, "Sell when ready": a raw card whose exact printing has no stock picture yet is still put on
# sale here (approved, FOR_SALE), exactly as the scan tile's "Sell when ready" does through this same route. The
# background Shopify pass (catalogue_maintenance.shopify_pass) looks at it again every six hours and lists it once
# a picture exists. The collection Sell used to answer "…so it cannot be listed. Try List it again", which sent
# the seller back to a button that could not help. One answer for both doors: ``waiting_for: "PICTURE"`` and this
# reason (the scan tile prints it as it is; the sheet puts "Not on sale yet:" in front). Only when the picture is
# the one thing missing. No flag: nothing about what is listed, or when, changes.
WAITING_FOR_PICTURE = "PICTURE"
NO_PICTURE_REASON = "Waiting for a shop picture. It lists by itself when the picture is ready."
# The publisher's own words for the missing stock picture (media_resolver, shopify_completeness).
PICTURE_BLOCKER = "canonical front image"
ALSO_NO_PICTURE = "There is also no shop picture for this version yet."


def picture_is_the_only_blocker(detail: Any) -> bool:
    """True only when every reason the publisher gave is the missing stock picture.

    Lead review, 14 Dec 2026: "it lists by itself when the picture is ready" must never be said while
    something else also stops the listing. No list of reasons, or any other reason in it, is not "only".
    """
    if not isinstance(detail, dict):
        return False
    raw = [str(entry) for entry in list(detail.get("missing") or []) + list(detail.get("blockers") or [])]
    return bool(raw) and all(PICTURE_BLOCKER in entry.casefold() for entry in raw)


def other_blocker_reasons(detail: Any) -> list[str]:
    """The publisher's reasons other than the missing picture, in plain words, then the picture fact."""
    if not isinstance(detail, dict):
        return _publication_reasons(detail)
    others = [str(entry) for entry in list(detail.get("missing") or []) + list(detail.get("blockers") or [])
              if PICTURE_BLOCKER not in str(entry).casefold()]
    if not others:
        return _publication_reasons(detail)
    text = " ".join(others).casefold()
    reasons: list[str] = []
    if "photo" in text or "media" in text:
        reasons.append("Needs its own front and back photos (graded cards, or cards that are not Near Mint).")
    if "shipping" in text:
        reasons.append("Drop Rate needs to finish the shipping setup for this kind of card.")
    if "condition" in text and "photo" not in text:
        reasons.append("Drop Rate needs to confirm the card's condition.")
    if not reasons:
        reasons.append("The shop could not list it yet. Still needed: " + ", ".join(others[:5]) + ".")
    return [*reasons, ALSO_NO_PICTURE]


def _detail_text(detail: Any) -> str:
    """Our own HTTPException detail as one short line for the log."""
    if isinstance(detail, dict):
        parts = ([str(detail.get("reason_code") or ""), str(detail.get("message") or "")]
                 + [str(item) for item in (detail.get("missing") or [])]
                 + [str(item) for item in (detail.get("blockers") or [])])
        return " | ".join(part for part in parts if part)
    return str(detail or "")


def _publication_reasons(detail: Any, picture: dict[str, Any] | None = None) -> list[str]:
    """Turn publisher blockers into short seller-facing reasons."""

    if isinstance(detail, dict) and detail.get("seller_reason"):
        return [str(detail["seller_reason"])]
    if picture and picture.get("reason"):
        # The stock picture is the reason; say so instead of asking for photos.
        return [str(picture["reason"])]
    if isinstance(detail, str):
        return [detail]
    if not isinstance(detail, dict):
        return ["Shopify could not list the card yet."]
    raw = list(detail.get("missing") or []) + list(detail.get("blockers") or [])
    text = " ".join(str(item) for item in raw).casefold()
    reasons: list[str] = []
    if "photo" in text or "media" in text or "image" in text:
        reasons.append("Needs its own front and back photos (graded cards, or cards that are not Near Mint).")
    if "shipping" in text:
        reasons.append("Drop Rate needs to finish the shipping setup for this kind of card.")
    if "condition" in text and "photo" not in text:
        reasons.append("Drop Rate needs to confirm the card's condition.")
    if not reasons:
        reasons.append(str(detail.get("message") or "Shopify could not list the card yet."))
    return reasons


# Drop Rate's approved packaging standards live in postage_profiles (cards:
# founder profiles, 25 Sep 2026). A seller or Drop Rate can change the
# seller's own profile later; existing profiles are never touched.
async def ensure_default_shipping_profile(connection: asyncpg.Connection, owner_id: UUID,
                                          user_id: UUID, *, graded: bool) -> None:
    await ensure_standard_profile(connection, owner_id, user_id, "GRADED_CARD" if graded else "RAW_CARD")


async def _dispatch_location(connection: asyncpg.Connection, owner_id: UUID) -> UUID:
    """The seller's own 'I post it myself' location (owner-scoped by RLS)."""

    existing = await connection.fetchval(
        "select id from tcg.storage_locations where owner_id=$1 and code=$2",
        owner_id,
        SELLER_DISPATCH_CODE,
    )
    if existing is not None:
        await connection.execute(
            "update tcg.storage_locations set active=true,version=version+1,updated_at=clock_timestamp() "
            "where id=$1 and owner_id=$2 and not active",
            existing,
            owner_id,
        )
        return existing
    return await connection.fetchval(
        """insert into tcg.storage_locations(owner_id,code,label,location_type,active,notes)
           values($1,$2,'I post it myself','OTHER',true,
                  'Created by one-tap selling: the seller keeps and posts this stock.')
           on conflict do nothing returning id""",
        owner_id,
        SELLER_DISPATCH_CODE,
    ) or await connection.fetchval(
        "select id from tcg.storage_locations where owner_id=$1 and code=$2",
        owner_id,
        SELLER_DISPATCH_CODE,
    )


async def _founder_location(connection: asyncpg.Connection, owner_id: UUID, requested: UUID | None,
                            current: UUID | None) -> UUID:
    if requested is not None:
        ok = await connection.fetchval(
            "select exists(select 1 from tcg.storage_locations where id=$1 and owner_id=$2 and active)",
            requested,
            owner_id,
        )
        if not ok:
            raise HTTPException(422, {"state": "BLOCKED", "reasons": ["Choose one of your active storage locations."]})
        return requested
    if current is not None:
        return current
    rows = await connection.fetch(
        "select id from tcg.storage_locations where owner_id=$1 and active order by created_at limit 2",
        owner_id,
    )
    if len(rows) == 1:
        return rows[0]["id"]
    if not rows:
        # Owner rule (4 Dec 2026): a founder presses the same Sell button as a
        # seller. A founder who has never set a storage location gets the same
        # default a seller gets ("I post it myself") instead of a refusal; a
        # founder with locations keeps choosing as before.
        return await _dispatch_location(connection, owner_id)
    if rows:
        # Plan 18 F2: do not stop the sale to ask. Use the place most of this
        # founder's stock for sale is already kept; it can be changed later.
        usual = await connection.fetchval(
            """select i.storage_location_id from tcg.inventory_items i
               join tcg.storage_locations l on l.id=i.storage_location_id and l.owner_id=i.owner_id and l.active
               where i.owner_id=$1 and i.status='APPROVED'
               group by i.storage_location_id order by count(*) desc, i.storage_location_id limit 1""",
            owner_id)
        if usual is not None:
            return usual
    raise HTTPException(422, {
        "state": "BLOCKED",
        "reasons": ["Choose where this card is stored."],
        "needs": "storage_location",
    })


@router.post("/{inventory_id}/sell")
async def sell(
    inventory_id: UUID,
    payload: SellRequest,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    access: Annotated[dict, Depends(require_owner_portal_request)],
) -> dict[str, Any]:
    settings = get_settings()
    founder = _is_founder(access)
    owner_id = access["owner_id"]

    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        locked = await connection.fetchrow(
            "select * from tcg.inventory_items where id=$1 and owner_id=$2 for update",
            inventory_id,
            owner_id,
        )
        if locked is None:
            raise HTTPException(404, "Inventory item not found")
        # Owner, 7 Dec 2026: Korean cards are kept in a collection, never sold (the database refuses too).
        from .korean_collection import refuse_korean_item  # noqa: PLC0415
        refuse_korean_item(locked)
        locked = dict(locked)
        if locked["version"] != payload.version:
            raise HTTPException(409, "This card changed. Refresh and try again.")
        if locked["status"] not in ACTIVE or locked["status"] == "WITHDRAWN":
            raise HTTPException(409, "Sold, reserved or withdrawn cards cannot be put on sale here.")
        item = dict(await connection.fetchrow(DETAIL_SQL, inventory_id, owner_id))

        condition = payload.condition if payload.condition is not None else item.get("condition")
        if not condition and not founder and not _graded(item) and item.get("product_type") == "CARD":
            # Owner decision 28 Nov 2026: an ungraded card with no condition
            # recorded sells as Near Mint. The seller can change it first.
            condition = PUBLISHABLE_RAW_CONDITION
        chosen_language = None
        if item.get("product_type") == "CARD" and language_missing(item):
            # Ask on the sheet instead of refusing; the answer is saved with the sale, in this transaction.
            chosen_language = await language_for_sale(connection, item, payload.language)
            item["language"] = chosen_language
        reasons = sell_blockers(item, condition=condition, price_minor=payload.store_price_minor)
        if reasons:
            raise HTTPException(422, {"state": "BLOCKED", "reasons": reasons})
        language_record = None
        from . import language_check  # noqa: PLC0415
        if language_check.enabled():
            # 12 Dec 2026: what our own scans read for this card against its recorded language (off by default).
            language_record = await language_check.sell_check(
                connection, item, locked, language_confirmed=payload.language_confirmed, user_id=user.user_id)

        if not founder and payload.who_posts == "DROP_RATE":
            target, basis, check_reason = "INSPECTION", "", None
            location_id = locked["storage_location_id"]
        else:
            if founder:
                location_id = await _founder_location(
                    connection, owner_id, payload.storage_location_id, locked["storage_location_id"])
            else:
                location_id = locked["storage_location_id"] or await _dispatch_location(connection, owner_id)

            source = locked.get("source_record") or {}
            if isinstance(source, str):
                source = json.loads(source)
            run_id = source.get("recognition_run_id") if isinstance(source, dict) else None
            run = feedback = None
            if run_id:
                run_row = await connection.fetchrow(
                    "select decision,top_catalogue_id,risk_flags from tcg.recognition_runs where id=$1 and owner_id=$2",
                    UUID(str(run_id)), owner_id)
                run = dict(run_row) if run_row else None
                feedback_row = await connection.fetchrow(
                    """select outcome,selected_catalogue_id from tcg.recognition_feedback
                       where run_id=$1 and owner_id=$2 order by created_at desc,id desc limit 1""",
                    UUID(str(run_id)), owner_id)
                feedback = dict(feedback_row) if feedback_row else None
            scan_same_card = False
            if (feedback is not None and feedback.get("selected_catalogue_id")
                    and item.get("catalogue_id")
                    and str(feedback["selected_catalogue_id"]) != str(item["catalogue_id"])):
                scan_same_card = bool(await connection.fetchval(
                    SAME_CARD_SQL, UUID(str(feedback["selected_catalogue_id"])), UUID(str(item["catalogue_id"]))))
            seller_only = seller_only_identity(source)
            value_unavailable = False
            if not founder:
                try:
                    # Savepoint: a failed lookup must not abort the sale's transaction.
                    async with connection.transaction():
                        item[SCREEN_VALUES_KEY] = await screen_values(connection, item)
                except Exception as exc:  # noqa: BLE001 - fail closed below, never 500
                    value_unavailable = True
                    log.error("QUICK_SELL_VALUE_LOOKUP_FAILED inventory_id=%s type=%s location=%s",
                              inventory_id, type(exc).__name__, _error_location(exc))
            basis, check_reason = identity_decision(
                item, founder=founder, run=run, feedback=feedback, price_minor=payload.store_price_minor,
                prior_basis=SELLER_BASIS_UNDER_LIMIT if seller_only else None, scan_same_card=scan_same_card)
            if value_unavailable and seller_listing_check_enabled() and not check_reason and (
                    basis == SELLER_BASIS_UNDER_LIMIT or (basis == "ALREADY_CONFIRMED" and seller_only)):
                # The seller's word only counts under £50; if the value cannot
                # be read right now, Drop Rate checks it instead of guessing.
                basis, check_reason = "", "Drop Rate will check this card's value before it goes on sale."
            if check_reason and seller_only and seller_listing_check_enabled():
                # Keep the marker while the card waits for Drop Rate, so a
                # later Stop and Sell cannot read it as already confirmed.
                basis = SELLER_BASIS_UNDER_LIMIT
            target = "INSPECTION" if check_reason else "APPROVED"
            if target == "APPROVED" and (not founder or not await connection.fetchval(
                    "select exists(select 1 from tcg.shopify_shipping_profiles where owner_id=$1 and active)",
                    owner_id)):
                # A founder with no shipping profile at all gets the seller's standard
                # default (owner rule, 4 Dec 2026); existing founder profiles are untouched.
                await ensure_default_shipping_profile(connection, owner_id, user.user_id, graded=_graded(item))

        quick_sell = {
            "who_posts": "DROP_RATE" if (not founder and payload.who_posts == "DROP_RATE") else "SELF",
            "identity_basis": basis or None,
            "actor_user_id": str(user.user_id),
            "at": datetime.now(timezone.utc).isoformat(),
        }
        if payload.origin:
            quick_sell["origin"] = payload.origin
            scan_source = locked.get("source_record") or {}
            if isinstance(scan_source, str):
                scan_source = json.loads(scan_source)
            quick_sell["scan_run_id"] = (scan_source.get("recognition_run_id")
                                         if isinstance(scan_source, dict) else None)
        row = await connection.fetchrow(
            """update tcg.inventory_items set
                 store_price_minor=$4,
                 condition=case when coalesce(grading_company,'')='' and coalesce(grade,'')='' then $5 else condition end,
                 storage_location_id=coalesce($6,storage_location_id),
                 language=coalesce($11,language),
                 status=$7,
                 sale_intent='FOR_SALE',
                 identity_confirmed=case when $8 then true else identity_confirmed end,
                 source_record=coalesce(source_record,'{}'::jsonb) || jsonb_build_object('quick_sell',$9::jsonb)
                   || coalesce($10::jsonb,'{}'::jsonb),
                 version=version+1,
                 updated_at=clock_timestamp()
               where id=$1 and owner_id=$2 and version=$3
               returning id,inventory_code,status,sale_intent,version,store_price_minor""",
            inventory_id, owner_id, payload.version, payload.store_price_minor, condition,
            location_id, target, target == "APPROVED", json.dumps(quick_sell),
            json.dumps({"language_check": language_record}) if language_record else None,
            chosen_language,
        )
        if row is None:
            raise HTTPException(409, "This card changed. Refresh and try again.")
        updated = dict(row)

    request_shopify_sync(request)
    if quick_sell["who_posts"] == "DROP_RATE":
        return jsonable_encoder({"state": "SEND_TO_DROP_RATE", "item": updated, "reasons": [
            "Send this card to Drop Rate. It goes on sale when it arrives."]})
    if target == "INSPECTION":
        return jsonable_encoder({"state": "CHECKING", "item": updated, "reasons": [check_reason]})
    if not (settings.shopify_seller_sync_enabled and settings.shopify_publish_enabled):
        return jsonable_encoder({"state": "QUEUED", "item": updated, "reasons": [
            "Approved. Shopify listing is switched off right now; it goes live once it is switched on."]})

    picture: dict[str, Any] = {}
    try:
        async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
            # Plan 18 F1: the listing shows the stock picture, prepared here.
            picture = await ensure_stock_image(
                connection, inventory_id=inventory_id, owner_id=owner_id, user_id=user.user_id)
            result = await publish_inventory_to_shopify(
                connection,
                inventory_id=inventory_id,
                owner_id=owner_id,
                expected_version=int(updated["version"]),
                actor_user_id=user.user_id,
                automation_event_id=None,
                request_id=request.state.request_id,
                test_mode=False,
            )
    except HTTPException as exc:
        if isinstance(exc.detail, dict) and exc.detail.get("seller_reason"):
            # Our own refusal with a plain reason (e.g. a pooled listing at a
            # different price, or a re-join Shopify did not confirm and that
            # was undone). The pool price is returned so the app can offer it.
            log.warning("QUICK_SELL_NOT_LISTED inventory_id=%s status=%s reason=%s code=%s",
                        inventory_id, exc.status_code, _detail_text(exc.detail)[:160],
                        exc.detail.get("reason_code"))
            body = {"state": "QUEUED", "item": updated,
                    "retrying": bool(exc.detail.get("retryable")),
                    "reasons": _publication_reasons(exc.detail, picture)}
            if exc.detail.get("pool_price_minor") is not None:
                body["pool_price_minor"] = exc.detail["pool_price_minor"]
            return jsonable_encoder(body)
        if exc.status_code in {422, 409}:
            # 3 Dec 2026: these refusals were never logged, so a card shown as
            # "Ready to sell" could not be traced. Log our own short reason.
            log.warning("QUICK_SELL_NOT_LISTED inventory_id=%s status=%s reason=%s picture=%s",
                        inventory_id, exc.status_code, _detail_text(exc.detail)[:160], picture.get("state"))
            if picture.get("state") == "NONE" and not _graded(item):
                if picture_is_the_only_blocker(exc.detail):
                    # Sell when ready: on sale in Drop Rate, listed by the background pass once a picture exists.
                    return jsonable_encoder({"state": "QUEUED", "item": updated, "retrying": False,
                                             "waiting_for": WAITING_FOR_PICTURE, "reasons": [NO_PICTURE_REASON]})
                # Something else also stops it: say that, never "it lists by itself".
                # (A slab also needs its own photos, so it keeps the publisher's reason below.)
                return jsonable_encoder({"state": "QUEUED", "item": updated, "retrying": False,
                                         "reasons": other_blocker_reasons(exc.detail)})
            return jsonable_encoder({"state": "QUEUED", "item": updated,
                                     "retrying": picture.get("state") in PICTURE_STILL_COMING,
                                     "reasons": _publication_reasons(exc.detail, picture)})
        log.warning("QUICK_SELL_NOT_LISTED inventory_id=%s status=%s reason=%s picture=%s",
                    inventory_id, exc.status_code, _detail_text(exc.detail)[:300], picture.get("state"))
        return jsonable_encoder({"state": "QUEUED", "retrying": True, "item": updated, "reasons": [
            "Approved. Shopify is busy; it will be listed automatically."]})
    except Exception as exc:
        # The card is already approved and committed above, so a database or
        # Shopify failure here must not surface as a 500. The publish ran in
        # its own transaction and rolled back; the background Shopify pass
        # (catalogue_maintenance.shopify_pass) picks up approved FOR_SALE
        # cards with no live link. Log only the type and code location: the
        # message can carry provider payloads.
        log.error(
            "QUICK_SELL_PUBLISH_FAILED inventory_id=%s request_id=%s type=%s location=%s",
            inventory_id, request.state.request_id, type(exc).__name__, _error_location(exc),
        )
        return jsonable_encoder({"state": "QUEUED", "retrying": True, "item": updated, "reasons": [
            "Listing is taking longer than usual; we'll keep trying."]})
    state = "LIVE" if result.get("status") in LIVE_STATUSES else "QUEUED"
    ebay = await _list_on_ebay(inventory_id, request, user, access) if state == "LIVE" else None
    return jsonable_encoder({
        "state": state, "item": updated, "reasons": [], "retrying": state != "LIVE",
        "shopify_status": result.get("status"),
        "ebay_status": ebay,
    })


@router.get("/{inventory_id}/sell-picture")
async def sell_picture(
    inventory_id: UUID,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    access: Annotated[dict, Depends(require_owner_portal_request)],
) -> dict[str, Any]:
    """Read only: will this card have a shop picture if it is sold now?

    ``READY``: yes (it exists, or Sell makes it). ``NONE``: not yet, so the Sell sheet offers "Sell when
    ready". ``UNKNOWN``: anything else (a slab, not a card, a rejected picture, a failed check): the sheet
    then shows the ordinary Sell. The same question Sell itself asks (``ensure_stock_image``), answered for
    every seller with no flag; the scan tile's own check and its flag are not touched.
    """

    owner_id = access["owner_id"]
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id,
                               readonly_snapshot=True) as connection:
        row = await connection.fetchrow(
            "select grading_company,grade from tcg.inventory_items where id=$1 and owner_id=$2",
            inventory_id, owner_id)
        if row is None:
            raise HTTPException(404, "Inventory item not found")
        if _graded(dict(row)):
            return {"picture": "UNKNOWN"}
        outlook = await stock_picture_outlook(connection, inventory_id=inventory_id, owner_id=owner_id)
    return {"picture": outlook if outlook in {"READY", "NONE"} else "UNKNOWN"}


async def _list_on_ebay(
    inventory_id: UUID,
    request: Request,
    user: AuthenticatedUser,
    access: dict,
) -> str | None:
    """List a card that just went live on Shopify on eBay too (owner decision 29 Nov).

    Runs only when the backend eBay channel is switched on, after Shopify has
    committed, and reuses every eBay gate in ``publish_inventory_to_ebay``.
    It never undoes or fails the Shopify sale: any refusal is returned as a
    short status and the card stays live on Shopify.
    """

    settings = get_settings()
    if not (
        getattr(settings, "ebay_seller_sync_enabled", False)
        and getattr(settings, "ebay_publish_enabled", False)
        and getattr(settings, "ebay_shared_store_owner_id", None)
    ):
        return None
    try:
        async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
            row = await connection.fetchrow(
                """select i.version,p.product_type from tcg.inventory_items i
                   join tcg.catalogue_products p on p.id=i.catalogue_id
                   where i.id=$1 and i.owner_id=$2""",
                inventory_id, access["owner_id"],
            )
        if row is None:
            return "NOT_LISTED"
        if ebay_listing_scope_blocker(access.get("owner_type"), row["product_type"]):
            return "NOT_SUPPORTED"
        result = await publish_inventory_to_ebay(
            inventory_id, EbayListRequest(version=int(row["version"])), request, user,
        )
        return str(result.get("status") or "LIVE")
    except HTTPException as exc:
        log.info(
            "QUICK_SELL_EBAY_NOT_LISTED inventory_id=%s request_id=%s status=%s",
            inventory_id, request.state.request_id, exc.status_code,
        )
        return "NOT_LISTED"
    except Exception as exc:
        log.error(
            "QUICK_SELL_EBAY_FAILED inventory_id=%s request_id=%s type=%s location=%s",
            inventory_id, request.state.request_id, type(exc).__name__, _error_location(exc),
        )
        return "NOT_LISTED"


@router.post("/{inventory_id}/stop-selling")
async def stop_selling(
    inventory_id: UUID,
    payload: StopRequest,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    access: Annotated[dict, Depends(require_owner_portal_request)],
) -> dict[str, Any]:
    """Keep the card in the collection and take it off Shopify and eBay."""

    result = await change_inventory_sale_intent(
        inventory_id,
        InventorySaleIntentChange(version=payload.version, sale_intent="PERSONAL_COLLECTION"),
        request,
        user,
    )
    return jsonable_encoder({"state": "IN_COLLECTION", "result": result})
