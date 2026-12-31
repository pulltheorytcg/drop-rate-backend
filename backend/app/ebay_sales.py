from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from html import escape
from typing import Annotated, Any
from uuid import UUID

import asyncpg
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field

from . import english_display
from .listing_names import LIBRARY_COLUMN, listing_view
from .access_control import require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .channel_alerts import (
    EBAY_ORDER_CONFLICT,
    EBAY_ORDER_NOT_RECORDED,
    EBAY_SALE_SHOPIFY_NOT_UPDATED,
    EBAY_UNMANAGED_ORDER_LINES,
    clear_channel_alert,
    raise_channel_alert,
)
from .db import user_connection
from .ebay_fees import line_paid_amount, record_fee_after_notification
from .ebay_refunds import record_refunds_after_notification
from .ebay_sell_client import EbaySellApiError, EbaySellClient
from .ebay_fulfillment import (
    build_shipping_fulfillment_payload,
    evaluate_shipping_fulfillment_preview,
)
from .ebay_reconciliation import reconcile_ebay_link
from .ebay_seller_connection import (
    EbayEffectiveSellerConfig,
    load_effective_seller_config,
    seller_client,
)
from .ownership import current_owner as _owner
from .media_resolver import resolve_media
from .settings import Settings, get_settings
from .shopify_client import ShopifyAdminClient, ShopifyApiError


logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/ebay", tags=["ebay-sales"])

EBAY_GB_CCG_SINGLE_CATEGORY_ID = "183454"
MAX_NOTIFICATION_BYTES = 512 * 1024
EBAY_INVENTORY_SCOPE = "https://api.ebay.com/oauth/api_scope/sell.inventory"
EBAY_ACCOUNT_SCOPE = "https://api.ebay.com/oauth/api_scope/sell.account"
EBAY_FULFILLMENT_SCOPE = "https://api.ebay.com/oauth/api_scope/sell.fulfillment"
EBAY_FULFILLMENT_READONLY_SCOPE = "https://api.ebay.com/oauth/api_scope/sell.fulfillment.readonly"
EBAY_NOTIFICATION_SCOPE = "https://api.ebay.com/oauth/api_scope/commerce.notification.subscription"
_NOTIFICATION_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{32,80}$")

_GRADER_IDS = {
    "PSA": "275010",
    "PROFESSIONAL SPORTS AUTHENTICATOR": "275010",
    "BCCG": "275011",
    "BVG": "275012",
    "BGS": "275013",
    "BECKETT": "275013",
    "CGC": "275015",
    "SGC": "275016",
    "ACE": "2750119",
    "ACE GRADING": "2750119",
}
_GRADE_IDS = {
    "10": "275020", "9.5": "275021", "9": "275022", "8.5": "275023",
    "8": "275024", "7.5": "275025", "7": "275026", "6.5": "275027",
    "6": "275028", "5.5": "275029", "5": "2750210", "4.5": "2750211",
    "4": "2750212", "3.5": "2750213", "3": "2750214", "2.5": "2750215",
    "2": "2750216", "1.5": "2750217", "1": "2750218",
    "AUTHENTIC": "2750219", "AUTHENTIC ALTERED": "2750220",
    "AUTHENTIC - TRIMMED": "2750221", "AUTHENTIC - COLOURED": "2750222",
}


class EbayListRequest(BaseModel):
    version: int = Field(ge=1)


class EbayShippingFulfillmentPreviewRequest(BaseModel):
    line_item_ids: list[str] = Field(min_length=1, max_length=50)
    shipping_carrier_code: str = Field(min_length=1, max_length=100)
    tracking_number: str = Field(min_length=1, max_length=200)


class EbayChannelConflict(RuntimeError):
    def __init__(self, link_id: UUID, status: str) -> None:
        super().__init__(f"Physical inventory is {status}; manual resolution is required")
        self.link_id = link_id
        self.status = status


def _seller_publish_missing(
    settings: Settings,
    effective: EbayEffectiveSellerConfig,
    *,
    include_publish_gate: bool,
) -> list[str]:
    required = {
        "eBay seller OAuth": effective.refresh_token,
        "eBay payment policy": effective.payment_policy_id,
        "eBay fulfilment policy": effective.fulfillment_policy_id,
        "eBay return policy": effective.return_policy_id,
        "eBay inventory location": effective.merchant_location_key,
        "eBay ORDER_CONFIRMATION destination": effective.notification_destination_id,
        "eBay ORDER_CONFIRMATION subscription": effective.notification_subscription_id,
        "eBay seller readiness": effective.status == "READY",
        "TCG_EBAY_NOTIFICATION_ENDPOINT": settings.ebay_notification_endpoint,
        "TCG_EBAY_NOTIFICATION_VERIFICATION_TOKEN": (
            settings.ebay_notification_verification_token
        ),
    }
    missing = [name for name, value in required.items() if not value]
    if include_publish_gate and not settings.ebay_publish_enabled:
        missing.append("TCG_EBAY_PUBLISH_ENABLED")
    return missing


def _notification_callback_settings(settings: Settings) -> tuple[str, str]:
    token = settings.ebay_notification_verification_token
    endpoint = settings.ebay_notification_endpoint
    if not token or not endpoint:
        raise HTTPException(
            status_code=503,
            detail="eBay order notification callback is not configured",
        )
    if not _NOTIFICATION_TOKEN_RE.fullmatch(token):
        raise HTTPException(
            status_code=503,
            detail="eBay order notification verification token is invalid",
        )
    return token, endpoint


def _shopify_client(settings: Settings) -> ShopifyAdminClient | None:
    if not (
        settings.shopify_shop_domain
        and settings.shopify_client_id
        and settings.shopify_client_secret
    ):
        return None
    return ShopifyAdminClient(
        shop_domain=settings.shopify_shop_domain,
        client_id=settings.shopify_client_id,
        client_secret=settings.shopify_client_secret,
        api_version=settings.shopify_api_version,
    )


def _channel_price(store_price_minor: int, markup_bps: int) -> int:
    if store_price_minor < 100:
        raise ValueError("Store Price must be at least £1")
    return max(100, (store_price_minor * (10_000 + markup_bps) + 5_000) // 10_000)


def _ebay_listing_price(store_price_minor: int, settings: Any) -> int:
    """eBay price that leaves the seller the Store Price after eBay's fees.

    eBay takes a percentage of item + postage, a per-order fee (higher above
    the order threshold) and a monthly listing fee. Solve
    ``price - pct*(price+postage) - per_order - listing >= target`` and round
    up to the penny so the seller never nets less than the Store Price.
    """

    target = _channel_price(
        store_price_minor, int(getattr(settings, "ebay_price_markup_bps", 0) or 0)
    )
    if not getattr(settings, "ebay_fee_cover_enabled", False):
        return target
    variable = int(settings.ebay_fee_variable_bps)
    if not 0 <= variable < 10_000:
        raise ValueError("eBay variable fee must be below 100%")
    postage = int(settings.ebay_standard_shipping_minor)
    listing = int(settings.ebay_listing_fee_minor)
    threshold = int(settings.ebay_per_order_fee_threshold_minor)
    price = target
    for per_order in (
        int(settings.ebay_per_order_fee_minor),
        int(settings.ebay_per_order_fee_large_minor),
    ):
        numerator = (target + per_order + listing) * 10_000 + variable * postage
        price = -(-numerator // (10_000 - variable))
        if price + postage <= threshold:
            return price
    return price


def _money_value(minor: int) -> str:
    return f"{Decimal(minor) / Decimal(100):.2f}"


def _parse_money_minor(value: object, currency: object) -> int:
    if str(currency or "").upper() != "GBP":
        raise ValueError("Only GBP eBay orders are supported")
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError("Invalid eBay monetary amount") from exc
    if amount < 0:
        raise ValueError("eBay monetary amount cannot be negative")
    return int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _grade_key(value: object) -> str:
    raw = str(value or "").strip().upper()
    if raw.endswith(".0"):
        raw = raw[:-2]
    return raw


def _condition_payload(item: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    grader = str(item.get("grading_company") or "").strip()
    grade = _grade_key(item.get("grade"))
    if grader or grade:
        grader_id = _GRADER_IDS.get(grader.upper())
        grade_id = _GRADE_IDS.get(grade)
        if not grader_id or not grade_id:
            raise HTTPException(
                status_code=409,
                detail="This graded card needs a supported eBay grader/grade mapping before listing",
            )
        descriptors: list[dict[str, Any]] = [
            {"name": "27501", "values": [grader_id]},
            {"name": "27502", "values": [grade_id]},
        ]
        certificate = str(item.get("certificate_number") or "").strip()
        if certificate:
            descriptors.append({"name": "27503", "additionalInfo": certificate[:30]})
        return "LIKE_NEW", descriptors

    if item.get("condition") != "Near Mint":
        raise HTTPException(
            status_code=409,
            detail="eBay v1 only publishes raw cards verified as Near Mint",
        )
    return "USED_VERY_GOOD", [{"name": "40001", "values": ["400010"]}]


EBAY_TITLE_MAX = 80

# eBay GB "Game" values for the games Drop Rate stocks; anything else is sent
# as stored rather than guessed.
_EBAY_GAME_NAMES = {
    "pokemon": "Pokémon TCG",
    "pokémon": "Pokémon TCG",
    "pokemon tcg": "Pokémon TCG",
    "one piece": "One Piece Card Game",
    "one piece card game": "One Piece Card Game",
    "dragon ball super": "Dragon Ball Super Card Game",
    "dragon ball super masters": "Dragon Ball Super Card Game",
    "dragon ball super fusion world": "Dragon Ball Super Card Game Fusion World",
    "yu-gi-oh!": "Yu-Gi-Oh! TCG",
    "yu-gi-oh": "Yu-Gi-Oh! TCG",
    "magic: the gathering": "Magic: The Gathering",
    "lorcana": "Disney Lorcana",
    "disney lorcana": "Disney Lorcana",
}
_EBAY_TITLE_GAME = {
    "Pokémon TCG": "Pokemon",
    "One Piece Card Game": "One Piece",
    "Dragon Ball Super Card Game": "Dragon Ball Super",
    "Dragon Ball Super Card Game Fusion World": "Dragon Ball Fusion World",
    "Yu-Gi-Oh! TCG": "Yu-Gi-Oh!",
    "Magic: The Gathering": "MTG",
    "Disney Lorcana": "Lorcana",
}
_EBAY_LANGUAGES = {
    "en": "English", "english": "English",
    "jp": "Japanese", "ja": "Japanese", "japanese": "Japanese",
    "kr": "Korean", "ko": "Korean", "korean": "Korean",
    "cn": "Chinese", "zh": "Chinese", "chinese": "Chinese",
    "fr": "French", "french": "French", "de": "German", "german": "German",
    "it": "Italian", "italian": "Italian", "es": "Spanish", "spanish": "Spanish",
}
_EBAY_LOGO_URL = (
    "https://cdn.shopify.com/s/files/1/1038/7482/2491/files/"
    "drop-rate-ebay-logo.png?v=1795963735"
)


def _clean(value: object) -> str:
    return " ".join(str(value or "").split())


def _ebay_game(item: dict[str, Any]) -> str:
    game = _clean(item.get("game"))
    return _EBAY_GAME_NAMES.get(game.casefold(), game)


def _ebay_language(item: dict[str, Any]) -> str:
    language = _clean(item.get("language"))
    return _EBAY_LANGUAGES.get(language.casefold(), language)


def _ebay_condition_label(item: dict[str, Any]) -> str:
    grade = _clean(item.get("grade"))
    if grade:
        return f"{_clean(item.get('grading_company'))} {grade}".strip()
    return "Near Mint"


def _fit_words(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text[:limit].rstrip()
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" -|,(")


def _ebay_title(item: dict[str, Any]) -> str:
    """Searchable title within eBay's 80 characters, never cut mid-word.

    Order: card name, number, set, game, language, condition/grade. When it is
    too long the least useful parts go first (game, then set), and only then
    is the card name shortened at a word boundary, so the number, language and
    grade always survive.
    """

    name = _clean(item.get("name"))
    number = _clean(item.get("card_number"))
    set_name = _clean(item.get("set_name"))
    game = _EBAY_TITLE_GAME.get(_ebay_game(item), _ebay_game(item))
    language = _ebay_language(item)
    condition = _ebay_condition_label(item)
    if item.get("variant") and _clean(item.get("variant")).casefold() not in {"normal", ""}:
        condition = f"{_clean(item.get('variant'))} {condition}"

    def build(parts: list[str]) -> str:
        return " ".join(part for part in parts if part)

    for optional in ([set_name, game], [set_name], []):
        title = build([name, number, *optional, language, condition])
        if len(title) <= EBAY_TITLE_MAX:
            return title
    tail = build([number, language, condition])
    room = EBAY_TITLE_MAX - len(tail) - 1
    return build([_fit_words(name, max(room, 10)), tail])[:EBAY_TITLE_MAX].rstrip()


def _ebay_description(item: dict[str, Any]) -> str:
    """Drop Rate branded HTML (inline styles only: eBay strips scripts/CSS)."""

    graded = bool(_clean(item.get("grade")))
    rows = [
        ("Card", item.get("name")),
        ("Game", _ebay_game(item)),
        ("Set", item.get("set_name")),
        ("Card number", item.get("card_number")),
        ("Rarity", item.get("rarity")),
        ("Variant", item.get("variant")),
        ("Language", _ebay_language(item)),
    ]
    if graded:
        rows.extend([
            ("Grading company", item.get("grading_company")),
            ("Grade", item.get("grade")),
            ("Certification", item.get("certificate_number") or "Not recorded"),
        ])
    else:
        rows.append(("Condition", "Ungraded, Near Mint or better"))
    cell = "padding:6px 10px;border-bottom:1px solid #e7e1d4;font-size:14px"
    table = "".join(
        f'<tr><td style="{cell};color:#6f7786;width:38%">{escape(label)}</td>'
        f'<td style="{cell};color:#071b3f;font-weight:bold">{escape(_clean(value))}</td></tr>'
        for label, value in rows if _clean(value)
    )
    photo_note = (
        '<p style="margin:12px 0 0;font-size:13px;color:#6f7786">The photo is a stock '
        "image of this card. You will receive the exact card described above, in the "
        "condition stated.</p>"
        if item.get("stock_image") else ""
    )
    badge = (
        'style="display:inline-block;margin:4px;padding:8px 12px;background:#071b3f;'
        'color:#ffffff;border-radius:8px;font-size:13px"'
    )
    return (
        '<div style="font-family:Arial,Helvetica,sans-serif;color:#10213f;'
        'background:#f8f4e8;padding:0 0 16px;max-width:900px;margin:0 auto">'
        '<div style="background:#071b3f;border-bottom:6px solid #ffc83d;'
        'text-align:center;padding:16px 12px">'
        f'<img src="{_EBAY_LOGO_URL}" alt="Drop Rate" style="max-width:240px;width:60%;height:auto">'
        '<p style="margin:6px 0 0;color:#22dff2;font-size:12px;letter-spacing:2px;'
        'font-weight:bold">TRADING CARDS &middot; TRACKED UK DELIVERY</p></div>'
        '<div style="background:#ffffff;margin:16px;padding:16px 20px;border-radius:10px;'
        'border-top:4px solid #22dff2">'
        f'<h2 style="margin:0 0 12px;color:#071b3f;font-size:22px">{escape(_clean(item.get("name")))}</h2>'
        f'<table style="width:100%;border-collapse:collapse">{table}</table>{photo_note}</div>'
        '<div style="text-align:center;margin:0 16px">'
        f'<span {badge}><b style="color:#ffc83d">Tracked delivery</b><br>Royal Mail Tracked</span>'
        f'<span {badge}><b style="color:#ffc83d">30-day returns</b><br>Returns accepted</span>'
        f'<span {badge}><b style="color:#ffc83d">UK business seller</b><br>DROP RATE LTD &middot; 17561112</span>'
        "</div></div>"
    )


def _ebay_card_name(item: dict[str, Any]) -> str:
    """Fit eBay's 65-character specific; retain full identity in description."""
    name = str(item.get("name") or "").strip()
    if len(name) <= 65:
        return name
    number = str(item.get("card_number") or "").strip()
    if number:
        # Catalogue titles can repeat the separately supplied Card Number before
        # a campaign/variant suffix. Remove only that exact redundant segment.
        prefix, separator, suffix = name.partition(f" - {number}")
        if separator and (not suffix or suffix.startswith(" (")):
            name = prefix + suffix
    if len(name) > 65:
        name = name[:65].rstrip()
        if " " in name:
            name = name.rsplit(" ", 1)[0]
    return name


def _ebay_aspects(item: dict[str, Any]) -> dict[str, list[str]]:
    graded = bool(_clean(item.get("grade")))
    rows = {
        "Game": _ebay_game(item),
        "Card Name": _ebay_card_name(item),
        "Set": item.get("set_name"),
        "Card Number": item.get("card_number"),
        "Language": _ebay_language(item),
        "Rarity": item.get("rarity"),
        # Grader and grade travel as condition descriptors (27501/27502), the
        # form eBay validates; free-text duplicates here could conflict.
        "Graded": "Yes" if graded else "No",
        "Features": (
            item.get("variant")
            if _clean(item.get("variant")).casefold() not in {"", "normal"}
            else None
        ),
    }
    return {
        key: [str(value).strip()]
        for key, value in rows.items()
        if value is not None and str(value).strip()
    }


def _inventory_payload(
    item: dict[str, Any],
    *,
    image_urls: list[str],
) -> dict[str, Any]:
    condition, descriptors = _condition_payload(item)
    item = dict(listing_view(item))  # English card and set names (15 Dec 2026)
    return {
        "availability": {"shipToLocationAvailability": {"quantity": 1}},
        "condition": condition,
        "conditionDescriptors": descriptors,
        "product": {
            "title": _ebay_title(item),
            "description": _ebay_description(item),
            "aspects": _ebay_aspects(item),
            "imageUrls": image_urls,
        },
    }


def _offer_payload(
    *,
    sku: str,
    price_minor: int,
    settings: Settings,
    effective: EbayEffectiveSellerConfig,
) -> dict[str, Any]:
    return {
        "sku": sku,
        "marketplaceId": settings.ebay_marketplace_id,
        "format": "FIXED_PRICE",
        "availableQuantity": 1,
        "categoryId": EBAY_GB_CCG_SINGLE_CATEGORY_ID,
        "merchantLocationKey": effective.merchant_location_key,
        "listingPolicies": {
            "paymentPolicyId": effective.payment_policy_id,
            "fulfillmentPolicyId": effective.fulfillment_policy_id,
            "returnPolicyId": effective.return_policy_id,
        },
        "pricingSummary": {
            "price": {"currency": "GBP", "value": _money_value(price_minor)}
        },
        "listingDuration": "GTC",
    }


def _offer_listing_id(offer: dict[str, Any]) -> str | None:
    listing = offer.get("listing")
    if isinstance(listing, dict):
        value = str(listing.get("listingId") or "").strip()
        if value:
            return value
    value = str(offer.get("listingId") or "").strip()
    return value or None


def _offer_is_live(offer: dict[str, Any]) -> bool:
    """Treat an offer as live only when eBay reports the offer as PUBLISHED."""

    return (
        str(offer.get("status") or "").strip().upper() == "PUBLISHED"
        and _offer_listing_id(offer) is not None
    )


async def _validate_seller_prerequisites(
    client: EbaySellClient,
    settings: Settings,
    effective: EbayEffectiveSellerConfig,
) -> None:
    location, payment, fulfillment, returns = await asyncio.gather(
        client.get_inventory_location(effective.merchant_location_key or ""),
        client.get_payment_policy(effective.payment_policy_id or ""),
        client.get_fulfillment_policy(effective.fulfillment_policy_id or ""),
        client.get_return_policy(effective.return_policy_id or ""),
    )
    if str(
        location.get("merchantLocationStatus")
        or location.get("locationStatus")
        or "ENABLED"
    ).upper() == "DISABLED":
        raise EbaySellApiError("Configured eBay inventory location is disabled")
    if payment.get("marketplaceId") not in {None, settings.ebay_marketplace_id}:
        raise EbaySellApiError("Configured eBay payment policy belongs to another marketplace")
    if fulfillment.get("marketplaceId") not in {None, settings.ebay_marketplace_id}:
        raise EbaySellApiError("Configured eBay fulfillment policy belongs to another marketplace")
    if returns.get("marketplaceId") not in {None, settings.ebay_marketplace_id}:
        raise EbaySellApiError("Configured eBay return policy belongs to another marketplace")
    if payment.get("immediatePay") is not True:
        raise EbaySellApiError(
            "Drop Rate requires an eBay payment policy with immediate payment enabled"
        )


async def _load_listing_plan(
    request: Request,
    user: AuthenticatedUser,
    inventory_id: UUID,
    expected_version: int,
    settings: Settings,
) -> dict[str, Any]:
    async with user_connection(
        request.app.state.db_pool, user.user_id, request.state.request_id
    ) as connection:
        owner = await _owner(connection)
        item = await connection.fetchrow(
            """
            select i.id, i.inventory_code, i.owner_id, i.acquisition_cost_minor,
                   i.catalogue_id,
                   i.currency, i.condition, i.grading_company, i.grade,
                   i.certificate_number, i.language, i.storage_location_id,
                   i.store_price_minor, i.identity_confirmed, i.status, i.sale_intent,
                   i.version,
                   i.condition_review_status,
                   p.product_type, p.game, p.name, p.set_name, p.card_number,
                   p.variant, p.rarity, """ + LIBRARY_COLUMN + """
            from tcg.inventory_items i
            join tcg.catalogue_products p on p.id = i.catalogue_id
            where i.id = $1 and i.owner_id = $2
            for update of i
            """,
            inventory_id,
            owner["id"],
        )
        if item is None:
            raise HTTPException(status_code=404, detail="Inventory item not found")
        # English display words for a Japanese printing's listing text (19 Dec 2026; switch off).
        row = dict((await english_display.attach_listing_text(connection, [dict(item)]))[0])
        if row["version"] != expected_version:
            raise HTTPException(status_code=409, detail="Inventory changed; refresh and try again")
        blockers: list[str] = []
        if row["product_type"] != "CARD":
            blockers.append("eBay v1 supports individual cards only")
        if row["status"] != "APPROVED":
            blockers.append("inventory must be APPROVED")
        if row["sale_intent"] != "FOR_SALE":
            blockers.append("inventory is in PERSONAL_COLLECTION")
        if not row["identity_confirmed"]:
            blockers.append("identity must be confirmed")
        if not row["language"]:
            blockers.append("language is required")
        if row["store_price_minor"] is None:
            blockers.append("Store Price is required")
        if row["storage_location_id"] is None:
            blockers.append("registered storage location is required")
        graded = bool(row["grade"] or row["grading_company"])
        # Graded slabs keep photo-backed verification (CLAUDE.md section 10).
        # Raw cards follow the Shopify rule: seller-declared Near Mint (owner
        # decision 29 Nov 2026), with the listing image chosen like Shopify's.
        if graded and row["condition_review_status"] != "VERIFIED_GRADED":
            blockers.append("photo-backed condition verification is required")
        if not graded and row["condition"] != "Near Mint":
            blockers.append("raw-card eBay v1 requires Near Mint")
        profile_key = "GRADED_CARD" if graded else "RAW_CARD"
        shipping_ready = await connection.fetchval(
            """
            select exists(
              select 1 from tcg.shopify_shipping_profiles
              where owner_id=$1 and profile_key=$2 and active
            )
            """,
            owner["id"],
            profile_key,
        )
        if not shipping_ready:
            blockers.append(f"{profile_key} shipping profile is required")

        media_rows = await connection.fetch(
            """
            select *
            from tcg.media_assets
            where media_kind='IMAGE'
              and side in ('FRONT','BACK')
              and (
                (scope='INVENTORY_ITEM' and owner_id=$1 and inventory_id=$2)
                -- A slab's stock picture is loaded too (owner decision 5 Dec 2026): it is only used
                -- second, after the slab's ready grader photo; the resolver decides.
                or (scope='CANONICAL_CARD' and catalogue_id=$3)
              )
            order by scope,
                     case side when 'FRONT' then 1 when 'BACK' then 2 else 3 end,
                     created_at, id
            """,
            owner["id"],
            inventory_id,
            row["catalogue_id"],
        )
        # The shared deterministic media resolver applies every rights, owner,
        # exact-identity and approval check (the same one Shopify uses). A slab gets
        # its ready grader photo first (then the stock picture), else this owner's
        # approved physical front and back photos.
        media_decision = resolve_media(
            row, [dict(media) for media in media_rows],
            channel="EBAY", purpose="LISTING",
        )
        blockers.extend(media_decision["blockers"])
        row["stock_image"] = bool(media_decision.get("stockImage"))
        if blockers:
            raise HTTPException(status_code=409, detail={"blockers": blockers})

        price_minor = _ebay_listing_price(int(row["store_price_minor"]), settings)
        existing = await connection.fetchrow(
            "select * from tcg.ebay_inventory_links where inventory_id=$1 for update",
            inventory_id,
        )
        if existing and existing["state"] == "SOLD":
            raise HTTPException(status_code=409, detail="eBay link is already sold")
        if existing and existing["state"] == "LIVE":
            return {
                "already_live": True,
                "link": dict(existing),
                "owner_id": owner["id"],
                "item": row,
            }

        link = await connection.fetchrow(
            """
            insert into tcg.ebay_inventory_links(
                inventory_id, owner_id, created_by_user_id, sku, marketplace_id,
                category_id, state, listed_price_minor, currency, markup_bps,
                inventory_version_snapshot, last_error_code
            ) values ($1,$2,$3,$4,$5,$6,'PUBLISHING',$7,'GBP',$8,$9,null)
            on conflict (inventory_id) do update
            set state='PUBLISHING',
                listed_price_minor=excluded.listed_price_minor,
                markup_bps=excluded.markup_bps,
                inventory_version_snapshot=excluded.inventory_version_snapshot,
                last_error_code=null,
                version=tcg.ebay_inventory_links.version+1,
                updated_at=clock_timestamp()
            returning *
            """,
            inventory_id, owner["id"], user.user_id, row["inventory_code"],
            settings.ebay_marketplace_id, EBAY_GB_CCG_SINGLE_CATEGORY_ID,
            price_minor, settings.ebay_price_markup_bps, row["version"],
        )
        await connection.execute(
            """
            insert into tcg.marketplace_audit_events(
              owner_id, actor_user_id, action, entity_type, entity_id, new_values, notes
            ) values ($1,$2,'EBAY_PUBLISH_STARTED','EBAY_INVENTORY_LINK',$3,$4::jsonb,$5)
            """,
            owner["id"], user.user_id, link["id"],
            json.dumps({"inventory_id": str(inventory_id), "price_minor": price_minor}),
            "Single-item eBay publish requested by the authenticated inventory owner",
        )
        return {
            "already_live": False,
            "link": dict(link),
            "owner_id": owner["id"],
            "item": row,
            "image_urls": media_decision["imageUrls"],
            "price_minor": price_minor,
        }


async def _mark_link_error(pool: Any, link_id: UUID, code: str) -> None:
    async with pool.acquire() as connection:
        version = await connection.fetchval('select version from tcg.ebay_inventory_links where id=$1', link_id)
        if version is not None:
            await connection.fetchval(
                'select tcg.record_ebay_channel_result($1,$2,\'ERROR\',null,null,null,$3)',
                link_id, version, code[:120])


@router.get("/seller-status", dependencies=[Depends(require_platform_admin_request)])
async def seller_status(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict[str, Any]:
    settings = get_settings()
    async with user_connection(
        request.app.state.db_pool, user.user_id, request.state.request_id
    ) as connection:
        owner = await _owner(connection)
    try:
        effective = await load_effective_seller_config(
            request.app.state.db_pool, settings, owner_id=owner["id"]
        )
    except (RuntimeError, ValueError) as exc:
        effective = EbayEffectiveSellerConfig(
            refresh_token=None,
            payment_policy_id=None,
            fulfillment_policy_id=None,
            return_policy_id=None,
            merchant_location_key=None,
            notification_destination_id=None,
            notification_subscription_id=None,
            connection_id=None,
            owner_id=owner["id"],
            status="ERROR",
            granted_scopes=(),
        )
        config_warning = str(exc)
    else:
        config_warning = None

    missing = _seller_publish_missing(
        settings, effective, include_publish_gate=True
    )
    result: dict[str, Any] = {
        "marketplace_id": settings.ebay_marketplace_id,
        "configured": not missing,
        "missing": missing,
        "publish_enabled": settings.ebay_publish_enabled,
        "price_markup_bps": settings.ebay_price_markup_bps,
        "category_id": EBAY_GB_CCG_SINGLE_CATEGORY_ID,
        "scope": "individual CCG cards only",
        "live_verified": False,
        "connection_status": effective.status,
    }
    if config_warning:
        result["warning"] = config_warning
        return result
    if not effective.refresh_token:
        return result

    try:
        client, effective = await seller_client(
            request.app.state.db_pool, settings, owner_id=owner["id"]
        )
        await client.user_access_token()
        scopes = client.granted_scopes
        result["granted_scopes"] = sorted(scopes)
        scope_ready = (
            EBAY_INVENTORY_SCOPE in scopes
            and EBAY_ACCOUNT_SCOPE in scopes
            and EBAY_FULFILLMENT_SCOPE in scopes
            and EBAY_FULFILLMENT_READONLY_SCOPE in scopes
            and EBAY_NOTIFICATION_SCOPE in scopes
        )
        config_ready = not _seller_publish_missing(
            settings, effective, include_publish_gate=False
        )
        if config_ready:
            await _validate_seller_prerequisites(client, settings, effective)
        result["live_verified"] = scope_ready and config_ready
        if not scope_ready:
            result["warning"] = "Seller token is missing required eBay scopes"
    except (EbaySellApiError, RuntimeError, ValueError) as exc:
        result["warning"] = getattr(exc, "detail", str(exc))
    return result


@router.get("/reconciliation", dependencies=[Depends(require_platform_admin_request)])
async def ebay_reconciliation(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    limit: int = Query(default=50, ge=1, le=50),
) -> dict[str, Any]:
    settings = get_settings()
    async with user_connection(
        request.app.state.db_pool, user.user_id, request.state.request_id
    ) as connection:
        owner = await _owner(connection)
        rows = await connection.fetch(
            """
            select
                eil.id as link_id,
                eil.inventory_id,
                eil.sku,
                eil.marketplace_id,
                eil.offer_id,
                eil.listing_id,
                eil.state,
                eil.listed_price_minor,
                eil.last_error_code,
                eil.last_verified_at,
                i.inventory_code,
                i.status as inventory_status,
                i.sale_intent,
                i.version as inventory_version
            from tcg.ebay_inventory_links eil
            join tcg.inventory_items i on i.id=eil.inventory_id
            where eil.owner_id=$1
            order by eil.updated_at desc, eil.id
            limit $2
            """,
            owner["id"],
            limit,
        )

    local_rows = [dict(row) for row in rows]
    if not local_rows:
        return {
            "marketplace_id": settings.ebay_marketplace_id,
            "checked": 0,
            "healthy": 0,
            "discrepancies": 0,
            "provider_errors": 0,
            "items": [],
            "read_only": True,
        }

    try:
        client, _effective = await seller_client(
            request.app.state.db_pool, settings, owner_id=owner["id"]
        )
        await client.user_access_token()
    except (EbaySellApiError, RuntimeError, ValueError) as exc:
        raise HTTPException(
            status_code=503,
            detail=getattr(exc, "detail", str(exc)),
        ) from exc

    semaphore = asyncio.Semaphore(4)

    async def _check(local: dict[str, Any]) -> dict[str, Any]:
        async with semaphore:
            try:
                offer_id = str(local.get("offer_id") or "").strip()
                offer: dict[str, Any] | None = None
                if offer_id:
                    offer = await client.get_offer(offer_id)
                else:
                    offers = await client.get_offers(sku=str(local["sku"]))
                    marketplace_offers = [
                        item for item in offers
                        if str(item.get("marketplaceId") or "")
                        == str(local.get("marketplace_id") or "")
                    ]
                    if len(marketplace_offers) == 1:
                        offer = marketplace_offers[0]
                    elif len(marketplace_offers) > 1:
                        return {
                            "link_id": str(local["link_id"]),
                            "inventory_id": str(local["inventory_id"]),
                            "inventory_code": local["inventory_code"],
                            "state": local["state"],
                            "healthy": False,
                            "discrepancies": ["REMOTE_MULTIPLE_OFFERS"],
                            "provider_error": None,
                            "remote": None,
                        }

                remote_inventory = await client.get_inventory_item(str(local["sku"]))
                comparison = reconcile_ebay_link(
                    local,
                    offer=offer,
                    inventory_item=remote_inventory,
                )
                return {
                    "link_id": str(local["link_id"]),
                    "inventory_id": str(local["inventory_id"]),
                    "inventory_code": local["inventory_code"],
                    "state": local["state"],
                    "inventory_status": local["inventory_status"],
                    "sale_intent": local["sale_intent"],
                    "healthy": comparison["healthy"],
                    "discrepancies": comparison["discrepancies"],
                    "provider_error": None,
                    "remote": comparison["remote"],
                }
            except EbaySellApiError as exc:
                return {
                    "link_id": str(local["link_id"]),
                    "inventory_id": str(local["inventory_id"]),
                    "inventory_code": local["inventory_code"],
                    "state": local["state"],
                    "healthy": False,
                    "discrepancies": ["PROVIDER_READ_FAILED"],
                    "provider_error": {
                        "detail": exc.detail,
                        "status_code": exc.status_code,
                        "retryable": exc.retryable,
                    },
                    "remote": None,
                }

    items = await asyncio.gather(*[_check(row) for row in local_rows])
    healthy_count = sum(1 for item in items if item["healthy"])
    provider_errors = sum(1 for item in items if item.get("provider_error"))
    return {
        "marketplace_id": settings.ebay_marketplace_id,
        "checked": len(items),
        "healthy": healthy_count,
        "discrepancies": len(items) - healthy_count,
        "provider_errors": provider_errors,
        "items": items,
        "read_only": True,
    }


@router.post(
    "/orders/{ebay_order_id}/shipping-fulfillment/preview",
    dependencies=[Depends(require_platform_admin_request)],
)
async def preview_ebay_shipping_fulfillment(
    ebay_order_id: str,
    payload: EbayShippingFulfillmentPreviewRequest,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict[str, Any]:
    order_id = ebay_order_id.strip()
    if not order_id or len(order_id) > 255:
        raise HTTPException(status_code=422, detail="Invalid eBay order ID")

    try:
        package = build_shipping_fulfillment_payload(
            [(line_item_id, 1) for line_item_id in payload.line_item_ids],
            shipping_carrier_code=payload.shipping_carrier_code,
            tracking_number=payload.tracking_number,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    settings = get_settings()
    async with user_connection(
        request.app.state.db_pool, user.user_id, request.state.request_id
    ) as connection:
        owner = await _owner(connection)
        rows = await connection.fetch(
            """
            select
                eol.order_id,
                eol.order_item_id,
                eol.inventory_id,
                eol.owner_id,
                eol.ebay_order_id,
                eol.ebay_line_item_id,
                eol.ebay_listing_id,
                o.source as order_source,
                o.source_reference,
                o.status as order_status,
                oi.inventory_id as order_item_inventory_id,
                oi.owner_id as order_item_owner_id,
                i.owner_id as inventory_owner_id,
                i.status as inventory_status,
                i.inventory_code
            from tcg.ebay_order_item_links eol
            join tcg.orders o on o.id=eol.order_id
            join tcg.order_items oi on oi.id=eol.order_item_id
            join tcg.inventory_items i on i.id=eol.inventory_id
            where eol.ebay_order_id=$1
              and eol.owner_id=$2
            order by eol.ebay_line_item_id,eol.id
            """,
            order_id,
            owner["id"],
        )

    if not rows:
        raise HTTPException(
            status_code=404,
            detail="No owner-scoped Drop Rate mapping exists for this eBay order",
        )

    try:
        client, _effective = await seller_client(
            request.app.state.db_pool,
            settings,
            owner_id=owner["id"],
        )
        remote_order, remote_fulfillments = await asyncio.gather(
            client.get_order(order_id),
            client.get_shipping_fulfillments(order_id),
        )
        evaluation = evaluate_shipping_fulfillment_preview(
            ebay_order_id=order_id,
            owner_id=str(owner["id"]),
            payload=package,
            local_rows=[dict(row) for row in rows],
            remote_order=remote_order,
            remote_fulfillments=remote_fulfillments,
        )
    except (EbaySellApiError, RuntimeError, ValueError) as exc:
        raise HTTPException(
            status_code=502 if getattr(exc, "retryable", False) else 409,
            detail=getattr(exc, "detail", str(exc)),
        ) from exc

    return jsonable_encoder(
        {
            "ebay_order_id": order_id,
            "package": package,
            "evaluation": evaluation,
            "local_mappings": [
                {
                    "ebay_line_item_id": row["ebay_line_item_id"],
                    "inventory_id": row["inventory_id"],
                    "inventory_code": row["inventory_code"],
                    "order_item_id": row["order_item_id"],
                }
                for row in rows
            ],
            "remote_fulfillments": remote_fulfillments,
            "read_only": True,
            "external_action_taken": False,
        }
    )


# Reserve capacity for the publisher's short queries while its advisory lock is held.
_ebay_publish_slots = asyncio.Semaphore(1)


@router.post("/listings/{inventory_id}", dependencies=[Depends(require_platform_admin_request)])
async def publish_inventory_to_ebay(
    inventory_id: UUID, payload: EbayListRequest, request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict[str, Any]:
    if request.app.state.db_pool.get_max_size() < 2:
        raise HTTPException(503, "eBay publishing requires a database pool of at least two connections")
    async with _ebay_publish_slots:
        async with request.app.state.db_pool.acquire() as lock_connection:
            key = f"ebay-publish:{inventory_id}"
            if not await lock_connection.fetchval("select pg_try_advisory_lock(hashtextextended($1,0))", key):
                raise HTTPException(409, "eBay sync is already in progress; refresh shortly")
            try:
                return await _publish_inventory_to_ebay(inventory_id, payload, request, user)
            finally:
                await lock_connection.fetchval("select pg_advisory_unlock(hashtextextended($1,0))", key)

async def _publish_inventory_to_ebay(
    inventory_id: UUID,
    payload: EbayListRequest,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict[str, Any]:
    settings = get_settings()
    async with user_connection(
        request.app.state.db_pool, user.user_id, request.state.request_id
    ) as connection:
        owner = await _owner(connection)
    effective = await load_effective_seller_config(
        request.app.state.db_pool, settings, owner_id=owner["id"]
    )
    missing = _seller_publish_missing(
        settings, effective, include_publish_gate=True
    )
    if missing:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "eBay seller connection is not ready",
                "missing": missing,
            },
        )

    plan = await _load_listing_plan(request, user, inventory_id, payload.version, settings)
    if plan["already_live"]:
        return jsonable_encoder({"status": "LIVE", **plan["link"], "idempotent": True})

    link_id = plan["link"]["id"]
    item = plan["item"]
    client, effective = await seller_client(
        request.app.state.db_pool, settings, owner_id=owner["id"]
    )
    try:
        await _validate_seller_prerequisites(client, settings, effective)
        await client.put_inventory_item(
            item["inventory_code"],
            _inventory_payload(item, image_urls=plan["image_urls"]),
        )
        offer_payload = _offer_payload(
            sku=item["inventory_code"],
            price_minor=plan["price_minor"],
            settings=settings,
            effective=effective,
        )
        # The listing's place in the eBay shop (ebay_shop_categories.py; switch
        # off by default). Never stops a publication: no category = as before.
        from .ebay_shop_categories import publish_category_names
        shop_categories = await publish_category_names(client, effective, item)
        if shop_categories:
            offer_payload["storeCategoryNames"] = shop_categories
        offer_id = str(plan["link"].get("offer_id") or "").strip()
        if not offer_id:
            offers = await client.get_offers(sku=item["inventory_code"])
            matching = [
                offer for offer in offers
                if str(offer.get("marketplaceId") or "") == settings.ebay_marketplace_id
            ]
            if len(matching) > 1:
                raise EbaySellApiError("Multiple eBay offers already exist for this Drop Rate SKU")
            if matching:
                offer_id = str(matching[0].get("offerId") or "").strip()
            if not offer_id:
                offer_id = await client.create_offer(offer_payload)
            else:
                await client.update_offer(offer_id, offer_payload)
        else:
            await client.update_offer(offer_id, offer_payload)

        offer = await client.get_offer(offer_id)
        listing_id = _offer_listing_id(offer) if _offer_is_live(offer) else None
        if not listing_id:
            listing_id = await client.publish_offer(offer_id)
        verified_offer = await client.get_offer(offer_id)
        verified_listing_id = _offer_listing_id(verified_offer)
        if (
            not _offer_is_live(verified_offer)
            or not verified_listing_id
            or verified_listing_id != listing_id
        ):
            raise EbaySellApiError("eBay listing publication could not be verified")
    except (EbaySellApiError, ValueError) as exc:
        await _mark_link_error(
            request.app.state.db_pool,
            link_id,
            ":".join([
                "PUBLISH",
                str(getattr(exc, "status_code", None) or "FAILED"),
                *[str(code) for code in (getattr(exc, "error_ids", None) or [])[:3]],
            ]),
        )
        raise HTTPException(
            status_code=502 if getattr(exc, "retryable", False) else 409,
            detail=getattr(exc, "detail", str(exc)),
        ) from exc

    stale = False
    async with user_connection(
        request.app.state.db_pool, user.user_id, request.state.request_id
    ) as connection:
        owner = await _owner(connection)
        current = await connection.fetchrow(
            "select status, sale_intent, version from tcg.inventory_items where id=$1 and owner_id=$2 for update",
            inventory_id, owner["id"],
        )
        link = await connection.fetchrow(
            "select * from tcg.ebay_inventory_links where id=$1 and owner_id=$2 for update",
            link_id, owner["id"],
        )
        if current is None or link is None:
            stale = True
        elif (
            current["status"] != "APPROVED"
            or current["sale_intent"] != "FOR_SALE"
            or current["version"] != plan["link"]["inventory_version_snapshot"]
        ):
            stale = True
            await connection.execute(
                """
                update tcg.ebay_inventory_links
                set state='ERROR', offer_id=$2, listing_id=$3,
                    last_error_code='INVENTORY_CHANGED_DURING_PUBLISH',
                    version=version+1, updated_at=clock_timestamp()
                where id=$1
                """,
                link_id, offer_id, listing_id,
            )
        else:
            link = await connection.fetchrow(
                """
                update tcg.ebay_inventory_links
                set state='LIVE', offer_id=$2, listing_id=$3,
                    published_at=coalesce(published_at,clock_timestamp()),
                    last_verified_at=clock_timestamp(), last_error_code=null,
                    withdrawal_reason=null, version=version+1,
                    updated_at=clock_timestamp()
                where id=$1
                returning *
                """,
                link_id, offer_id, listing_id,
            )
            await connection.execute(
                """
                insert into tcg.marketplace_audit_events(
                  owner_id, actor_user_id, action, entity_type, entity_id, new_values, notes
                ) values ($1,$2,'EBAY_PUBLISHED','EBAY_INVENTORY_LINK',$3,$4::jsonb,$5)
                """,
                owner["id"], user.user_id, link_id,
                json.dumps({"offer_id": offer_id, "listing_id": listing_id}),
                "eBay publication verified after remote read-back",
            )
    if stale:
        try:
            await client.withdraw_offer(offer_id)
        except EbaySellApiError:
            logger.exception("Failed to withdraw stale eBay publication for link %s", link_id)
        raise HTTPException(
            status_code=409,
            detail="Inventory changed while eBay was publishing; listing was withdrawn or flagged for review",
        )
    return jsonable_encoder({"status": "LIVE", **dict(link), "idempotent": False})


async def _links_for_inventory(pool: Any, inventory_ids: list[str]) -> list[dict[str, Any]]:
    if not inventory_ids:
        return []
    async with pool.acquire() as connection:
        rows = await connection.fetch(
            """
            select * from tcg.ebay_inventory_links
            where inventory_id = any($1::uuid[])
              and state in ('LIVE','WITHDRAWN','ERROR')
            order by created_at
            """,
            inventory_ids,
        )
    return [dict(row) for row in rows]


async def withdraw_ebay_for_inventory(
    pool: Any,
    inventory_ids: list[str],
    *,
    reason: str,
) -> None:
    links = await _links_for_inventory(pool, inventory_ids)
    candidates = [
        link for link in links if link["state"] in {"LIVE", "ERROR"}
    ]
    if not candidates:
        return
    settings = get_settings()
    for link in candidates:
        try:
            client, _ = await seller_client(
                pool, settings, owner_id=UUID(str(link["owner_id"]))
            )
            offer_id = str(link.get("offer_id") or "").strip()
            if not offer_id:
                offers = await client.get_offers(sku=str(link["sku"]))
                matching = [
                    offer for offer in offers
                    if str(offer.get("marketplaceId") or "")
                    == settings.ebay_marketplace_id
                ]
                if len(matching) > 1:
                    raise EbaySellApiError(
                        "Multiple eBay offers exist for inventory being withdrawn"
                    )
                if matching:
                    offer_id = str(matching[0].get("offerId") or "").strip()

            if offer_id:
                offer = await client.get_offer(offer_id)
                if _offer_is_live(offer):
                    await client.withdraw_offer(offer_id)
                    offer = await client.get_offer(offer_id)
                if _offer_is_live(offer):
                    raise EbaySellApiError(
                        "eBay offer still appears published after withdrawal"
                    )
            elif link["state"] == "LIVE":
                raise EbaySellApiError(
                    "Live eBay link has no recoverable remote offer"
                )

            async with pool.acquire() as connection:
                recorded = await connection.fetchval(
                    "select tcg.record_ebay_channel_result($1,$2,'WITHDRAWN',$3,null,$4,null)",
                    link["id"], link["version"], offer_id or None, reason)
                if not recorded:
                    raise EbaySellApiError('eBay withdrawal completed but inventory changed; refresh and retry')
        except (EbaySellApiError, RuntimeError, ValueError) as exc:
            await _mark_link_error(pool, link["id"], f"CROSS_CHANNEL:{reason}")
            if isinstance(exc, EbaySellApiError):
                raise exc
            raise EbaySellApiError(
                "Cannot withdraw eBay inventory: seller authorisation is unavailable"
            ) from exc


async def restore_ebay_after_shopify_release(pool: Any, inventory_ids: list[str]) -> None:
    links = await _links_for_inventory(pool, inventory_ids)
    candidates = [
        link for link in links
        if link["state"] == "WITHDRAWN" and link.get("withdrawal_reason") == "SHOPIFY_RESERVED"
    ]
    if not candidates:
        return
    settings = get_settings()
    for link in candidates:
        try:
            client, _ = await seller_client(
                pool, settings, owner_id=UUID(str(link["owner_id"]))
            )
        except (RuntimeError, ValueError) as exc:
            await _mark_link_error(pool, link["id"], "RESTORE_EBAY_AUTH_MISSING")
            raise EbaySellApiError(
                "Cannot restore eBay listing: seller authorisation is missing"
            ) from exc
        async with pool.acquire() as connection:
            ready = await connection.fetchval('select tcg.ebay_restore_ready($1)', link['id'])
            item = await connection.fetchrow(
                "select status, sale_intent, store_price_minor from tcg.inventory_items where id=$1",
                link["inventory_id"])
        back_on_sale = bool(item and item["status"] == "APPROVED" and item["sale_intent"] == "FOR_SALE")
        if not ready:
            # Not for sale any more: nothing to restore. Back on sale on Shopify
            # but not allowed back on eBay: say so on the link, never silently.
            if back_on_sale:
                await _mark_link_error(pool, link["id"], "RESTORE_NOT_READY")
            continue
        # The eBay price rule (fee cover) lives in settings, so the price is
        # checked here: never re-publish a price the store price has moved away from.
        try:
            target_price = _ebay_listing_price(int(item["store_price_minor"]), settings)
        except (TypeError, ValueError):
            target_price = None
        if target_price != int(link["listed_price_minor"]):
            await _mark_link_error(pool, link["id"], "RESTORE_PRICE_CHANGED")
            continue
        try:
            listing_id = await client.publish_offer(str(link["offer_id"]))
            offer = await client.get_offer(str(link["offer_id"]))
            verified = _offer_listing_id(offer)
            if not _offer_is_live(offer) or not verified or verified != listing_id:
                raise EbaySellApiError("Restored eBay offer could not be verified")
            async with pool.acquire() as connection:
                recorded = await connection.fetchval(
                    "select tcg.record_ebay_channel_result($1,$2,'LIVE',null,$3,null,null)",
                    link['id'], link['version'], verified)
                if not recorded:
                    await client.withdraw_offer(str(link['offer_id']))
                    raise EbaySellApiError('Inventory changed during eBay restoration; offer withdrawn')
        except EbaySellApiError as exc:
            await _mark_link_error(pool, link["id"], "RESTORE_AFTER_SHOPIFY_RELEASE")
            raise exc


async def sync_ebay_after_shopify_result(pool: Any, result: dict[str, Any]) -> None:
    action = str(result.get("action") or "")
    items = result.get("items") or []
    inventory_ids = [
        str(item.get("inventory_id"))
        for item in items
        if isinstance(item, dict) and item.get("inventory_id")
    ]
    if not inventory_ids:
        return
    if action in {
        "PENDING_ORDER_RESERVED",
        "PENDING_ORDER_ALREADY_RESERVED",
    }:
        await withdraw_ebay_for_inventory(pool, inventory_ids, reason="SHOPIFY_RESERVED")
    elif action in {"PAID_ORDER_RECORDED", "ORDER_ALREADY_RECORDED", "ORDER_ALREADY_FINALIZED"}:
        await withdraw_ebay_for_inventory(pool, inventory_ids, reason="SHOPIFY_SOLD")
    elif action == "PENDING_ORDER_RELEASED":
        await restore_ebay_after_shopify_release(pool, inventory_ids)


def _decode_signature_header(value: str) -> tuple[str, bytes]:
    try:
        decoded = base64.b64decode(value.strip(), validate=True)
        payload = json.loads(decoded.decode("utf-8"))
    except (ValueError, binascii.Error, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Invalid eBay signature header") from exc
    if not isinstance(payload, dict):
        raise ValueError("Invalid eBay signature header")
    kid = str(payload.get("kid") or "").strip()
    signature_text = str(payload.get("signature") or "").strip()
    if not kid or not signature_text:
        raise ValueError("Incomplete eBay signature header")
    try:
        signature = base64.b64decode(signature_text, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ValueError("Invalid eBay signature bytes") from exc
    return kid, signature


def _hash_algorithm(name: object) -> hashes.HashAlgorithm:
    value = str(name or "").replace("-", "").upper()
    mapping: dict[str, hashes.HashAlgorithm] = {
        "SHA1": hashes.SHA1(),
        "SHA256": hashes.SHA256(),
        "SHA384": hashes.SHA384(),
        "SHA512": hashes.SHA512(),
    }
    if value not in mapping:
        raise ValueError("Unsupported eBay notification digest")
    return mapping[value]


def verify_ebay_notification_signature(
    payload: dict[str, Any],
    signature_header: str,
    public_key_payload: dict[str, Any],
) -> bool:
    kid, signature = _decode_signature_header(signature_header)
    returned_kid = str(
        public_key_payload.get("keyId")
        or public_key_payload.get("kid")
        or kid
    ).strip()
    if returned_kid != kid:
        return False
    key_text = str(public_key_payload.get("key") or "").strip()
    if not key_text:
        return False
    try:
        if "BEGIN PUBLIC KEY" in key_text:
            public_key = serialization.load_pem_public_key(key_text.encode("ascii"))
        else:
            public_key = serialization.load_der_public_key(base64.b64decode(key_text))
    except (ValueError, TypeError):
        return False

    message = json.dumps(
        payload, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    try:
        digest = _hash_algorithm(public_key_payload.get("digest"))
    except ValueError:
        return False
    algorithm = str(public_key_payload.get("algorithm") or "").upper()
    try:
        if isinstance(public_key, ec.EllipticCurvePublicKey) or "EC" in algorithm:
            public_key.verify(signature, message, ec.ECDSA(digest))
        elif isinstance(public_key, rsa.RSAPublicKey) or "RSA" in algorithm:
            public_key.verify(signature, message, padding.PKCS1v15(), digest)
        else:
            return False
    except Exception:
        return False
    return True


def _notification_identity(payload: dict[str, Any]) -> tuple[str, str]:
    metadata = payload.get("metadata")
    notification = payload.get("notification")
    if not isinstance(metadata, dict) or not isinstance(notification, dict):
        raise HTTPException(status_code=400, detail="Invalid eBay notification envelope")
    topic = str(metadata.get("topic") or "").strip()
    notification_id = str(notification.get("notificationId") or "").strip()
    if topic != "ORDER_CONFIRMATION" or not notification_id:
        raise HTTPException(status_code=400, detail="Unsupported eBay notification")
    return notification_id, topic


def _notification_order_id(payload: dict[str, Any]) -> str:
    notification = payload.get("notification")
    data = notification.get("data") if isinstance(notification, dict) else None
    order = data.get("order") if isinstance(data, dict) else None
    order_id = str(order.get("orderId") or "").strip() if isinstance(order, dict) else ""
    if not order_id:
        raise HTTPException(status_code=400, detail="eBay notification is missing orderId")
    return order_id


def _order_line_rows(order: dict[str, Any], *, single_unit: bool = True) -> list[dict[str, Any]]:
    lines = order.get("lineItems")
    if not isinstance(lines, list) or not lines:
        raise ValueError("eBay order has no line items")
    rows: list[dict[str, Any]] = []
    for line in lines:
        if not isinstance(line, dict):
            raise ValueError("eBay order line is invalid")
        listing_id = str(
            line.get("legacyItemId")
            or line.get("listingId")
            or ""
        ).strip()
        line_item_id = str(line.get("lineItemId") or "").strip()
        quantity = int(line.get("quantity") or 0)
        money = line_paid_amount(line)
        if not listing_id or not line_item_id or quantity < 1 or not isinstance(money, dict):
            raise ValueError("eBay order line is missing its listing, line, quantity or price")
        if single_unit and quantity != 1:
            raise ValueError("eBay v1 requires one physical unit per order line")
        rows.append({
            "listing_id": listing_id,
            "line_item_id": line_item_id,
            "quantity": quantity,
            "sale_price_minor": _parse_money_minor(money.get("value"), money.get("currency")),
        })
    return rows


def _order_postage_minor(pricing: Any) -> int:
    """Postage the buyer paid. ``deliveryCost`` is before eBay's (negative) ``deliveryDiscount``."""

    if not isinstance(pricing, dict) or not isinstance(pricing.get("deliveryCost"), dict):
        return 0
    delivery = pricing["deliveryCost"]
    postage = _parse_money_minor(delivery.get("value"), delivery.get("currency"))
    discount = pricing.get("deliveryDiscount")
    if isinstance(discount, dict) and discount.get("value") not in (None, ""):
        amount = str(discount["value"]).strip().removeprefix("-")
        postage -= _parse_money_minor(amount, discount.get("currency"))
    return max(postage, 0)


def _allocate_minor(total: int, weights: list[int]) -> list[int]:
    if not weights:
        return []
    if total == 0:
        return [0] * len(weights)
    weight_total = sum(weights)
    if weight_total <= 0:
        base, remainder = divmod(total, len(weights))
        return [base + (1 if index < remainder else 0) for index in range(len(weights))]
    raw = [total * weight // weight_total for weight in weights]
    remainder = total - sum(raw)
    for index in range(remainder):
        raw[index % len(raw)] += 1
    return raw


async def _split_managed_ebay_lines(
    pool: Any, order: dict[str, Any], rows: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(lines Drop Rate manages, lines it does not) for one eBay order.

    A line is Drop Rate's when its listing has EVER been linked, in any state,
    so a double sale still fails loudly. The SKU counts too: a listing that
    sells before its number is saved, or an earlier listing of a relisted card,
    is then refused and alerted rather than waved through as not ours. Anything
    else was listed on eBay by hand; it is skipped, not a reason to leave the
    order's Drop Rate cards on sale elsewhere (as Shopify orders already do).
    """

    details = {str(line.get("lineItemId") or "").strip(): line for line in order["lineItems"]}
    skus = {line_id: str(line.get("sku") or "").strip() for line_id, line in details.items()}
    async with pool.acquire() as connection:
        links = await connection.fetch(
            """
            select listing_id, sku from tcg.ebay_inventory_links
            where listing_id = any($1::text[]) or sku = any($2::text[])
            """,
            [row["listing_id"] for row in rows], [sku for sku in skus.values() if sku],
        )
    listing_ids = {str(link["listing_id"]) for link in links if link["listing_id"]}
    linked_skus = {str(link["sku"]) for link in links if link["sku"]}
    managed: list[dict[str, Any]] = []
    unmanaged: list[dict[str, Any]] = []
    for row in rows:
        sku = skus[row["line_item_id"]]
        if row["listing_id"] in listing_ids or sku in linked_skus:
            managed.append(row)
            continue
        title = " ".join(str(details[row["line_item_id"]].get("title") or "").split())[:200]
        unmanaged.append({**row, "sku": sku or None, "title": title or None})
    return managed, unmanaged


async def _flag_unmanaged_ebay_lines(pool: Any, order_id: str, result: dict[str, Any]) -> None:
    """One founder alert per order naming what Drop Rate does not manage. Never raises."""

    lines = result.get("unmanaged_lines")
    if not lines:
        return
    whole_order = not result.get("inventory_ids")
    logger.warning("EBAY_UNMANAGED_ORDER_LINES order=%s lines=%s whole_order=%s", order_id, len(lines), whole_order)
    names = "; ".join(
        f"{line['quantity']} x {line['title'] or 'eBay listing ' + line['listing_id']}"
        + (f" (SKU {line['sku']})" if line["sku"] else "")
        for line in lines[:10])
    more = f"; and {len(lines) - 10} more" if len(lines) > 10 else ""
    await raise_channel_alert(
        pool, EBAY_UNMANAGED_ORDER_LINES, order_id,
        metadata={"whole_order": whole_order, "lines": lines}, extra_detail=f"Items: {names}{more}.")


async def _record_ebay_order(pool: Any, order: dict[str, Any]) -> dict[str, Any]:
    """Record the order's Drop Rate cards as sold.

    ``unmanaged_lines`` is added to the result when the order also has items
    Drop Rate does not manage. An order with nothing of Drop Rate's records
    nothing and returns ``UNMANAGED_ORDER``.
    """

    order_id = str(order.get("orderId") or "").strip()
    if not order_id:
        raise ValueError("eBay order response is missing orderId")
    lines = _order_line_rows(order, single_unit=False)
    pricing = order.get("pricingSummary")
    shipping_total = _order_postage_minor(pricing)
    shipping_allocations = _allocate_minor(
        shipping_total, [line["sale_price_minor"] for line in lines]
    )
    # Postage is shared over the whole order first, so the recorded cards are
    # credited only with their own part of it.
    lines = [{**line, "shipping_minor": shipping_allocations[index]} for index, line in enumerate(lines)]
    managed, unmanaged = await _split_managed_ebay_lines(pool, order, lines)
    if not managed:
        return {"action": "UNMANAGED_ORDER", "order_id": None, "inventory_ids": [], "unmanaged_lines": unmanaged}
    if any(line["quantity"] != 1 for line in managed):
        # A Drop Rate listing is one physical card; more than one sold is a fault.
        raise ValueError("eBay v1 requires one physical unit per order line")
    result = await _record_managed_ebay_lines(pool, order, order_id, managed)
    return {**result, "unmanaged_lines": unmanaged} if unmanaged else result


async def _record_managed_ebay_lines(
    pool: Any, order: dict[str, Any], order_id: str, lines: list[dict[str, Any]],
) -> dict[str, Any]:
    created_at = str(order.get("creationDate") or "").strip()
    try:
        placed_at = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    except ValueError:
        placed_at = datetime.now(timezone.utc)

    # Shared-store orders may contain inventory belonging to several sellers.
    # A backend-only database function resolves ownership and commits all lines
    # atomically, preserving the existing commission triggers and replay guard.
    if get_settings().ebay_shared_store_owner_id:
        async with pool.acquire() as connection:
            result = await connection.fetchval(
                "select tcg.record_shared_ebay_order($1,$2,$3::jsonb)",
                order_id, placed_at, json.dumps(lines),
            )
        if result["action"] == "CHANNEL_CONFLICT":
            raise EbayChannelConflict(UUID(result["link_id"]), result["state"])
        return result

    async with pool.acquire() as connection:
        async with connection.transaction():
            existing = await connection.fetchrow(
                "select id from tcg.orders where source='EBAY' and source_reference=$1",
                order_id,
            )
            if existing:
                rows = await connection.fetch(
                    """
                    select oi.inventory_id
                    from tcg.order_items oi
                    where oi.order_id=$1
                    order by oi.created_at
                    """,
                    existing["id"],
                )
                return {
                    "action": "ORDER_ALREADY_RECORDED",
                    "order_id": str(existing["id"]),
                    "inventory_ids": [str(row["inventory_id"]) for row in rows],
                }

            listing_ids = [line["listing_id"] for line in lines]
            links = await connection.fetch(
                """
                select eil.*, i.status as inventory_status, i.sale_intent,
                       i.acquisition_cost_minor, i.version as inventory_version
                from tcg.ebay_inventory_links eil
                join tcg.inventory_items i on i.id=eil.inventory_id
                where eil.listing_id = any($1::text[])
                for update of eil, i
                """,
                listing_ids,
            )
            by_listing = {str(link["listing_id"]): link for link in links}
            if len(by_listing) != len(set(listing_ids)):
                raise ValueError("eBay order contains a listing not managed by Drop Rate")

            owner_ids = {link["owner_id"] for link in links}
            if len(owner_ids) != 1:
                raise ValueError("eBay v1 order spans multiple owners")
            owner_id = next(iter(owner_ids))
            actor_user_id = links[0]["created_by_user_id"]
            await connection.execute(
                "select set_config('tcg.user_id',$1,true)",
                str(actor_user_id),
            )
            await connection.execute(
                "select set_config('tcg.request_id',$1,true)",
                f"ebay:{order_id}",
            )

            for line in lines:
                link = by_listing[line["listing_id"]]
                status = str(link["inventory_status"])
                if status != "APPROVED":
                    raise EbayChannelConflict(link["id"], status)
                if link["sale_intent"] != "FOR_SALE":
                    raise EbayChannelConflict(link["id"], "PERSONAL_COLLECTION")

            internal_order = await connection.fetchrow(
                """
                insert into tcg.orders(
                  source,source_reference,order_number,currency,status,placed_at
                ) values ('EBAY',$1,$2,'GBP','PAID',$3)
                returning id
                """,
                order_id, order_id, placed_at,
            )
            inventory_ids: list[str] = []
            for line in lines:
                link = by_listing[line["listing_id"]]
                item = await connection.fetchrow(
                    """
                    update tcg.inventory_items
                    set status='SOLD', version=version+1, updated_at=clock_timestamp()
                    where id=$1 and status='APPROVED' and sale_intent='FOR_SALE'
                    returning id, acquisition_cost_minor
                    """,
                    link["inventory_id"],
                )
                if item is None:
                    raise EbayChannelConflict(link["id"], "CONCURRENT_CHANGE")
                order_item = await connection.fetchrow(
                    """
                    insert into tcg.order_items(
                      order_id,inventory_id,owner_id,sale_price_minor,discount_minor,
                      cost_basis_minor,sold_at
                    ) values ($1,$2,$3,$4,0,$5,$6)
                    returning id
                    """,
                    internal_order["id"], link["inventory_id"], owner_id,
                    line["sale_price_minor"], item["acquisition_cost_minor"], placed_at,
                )
                await connection.execute(
                    """
                    insert into tcg.ebay_order_item_links(
                      order_id,order_item_id,inventory_id,owner_id,created_by_user_id,
                      ebay_order_id,ebay_line_item_id,ebay_listing_id
                    ) values ($1,$2,$3,$4,$5,$6,$7,$8)
                    """,
                    internal_order["id"], order_item["id"], link["inventory_id"], owner_id,
                    actor_user_id, order_id, line["line_item_id"], line["listing_id"],
                )
                await connection.execute(
                    """
                    insert into tcg.financial_ledger_entries(
                      owner_id,order_id,order_item_id,entry_type,amount_minor,currency,
                      funds_status,source_key
                    ) values ($1,$2,$3,'SALE_REVENUE',$4,'GBP','PENDING',$5)
                    """,
                    owner_id, internal_order["id"], order_item["id"],
                    line["sale_price_minor"],
                    f"ebay:{order_id}:{line['line_item_id']}:sale",
                )
                shipping_share = line["shipping_minor"]
                if shipping_share:
                    await connection.execute(
                        """
                        insert into tcg.financial_ledger_entries(
                          owner_id,order_id,order_item_id,entry_type,amount_minor,currency,
                          funds_status,source_key
                        ) values ($1,$2,$3,'SHIPPING_REVENUE',$4,'GBP','PENDING',$5)
                        """,
                        owner_id, internal_order["id"], order_item["id"], shipping_share,
                        f"ebay:{order_id}:{line['line_item_id']}:shipping",
                    )
                await connection.execute(
                    """
                    update tcg.ebay_inventory_links
                    set state='SOLD', sold_at=clock_timestamp(),
                        last_verified_at=clock_timestamp(), last_error_code=null,
                        version=version+1, updated_at=clock_timestamp()
                    where id=$1
                    """,
                    link["id"],
                )
                await connection.execute(
                    """
                    update tcg.shopify_inventory_links
                    set sync_state='SOLD', sold_at=coalesce(sold_at,clock_timestamp()),
                        version=version+1, last_synced_at=clock_timestamp()
                    where inventory_id=$1 and sync_state in ('DRAFT','PUBLISHED','ERROR')
                    """,
                    link["inventory_id"],
                )
                inventory_ids.append(str(link["inventory_id"]))
            return {
                "action": "EBAY_ORDER_RECORDED",
                "order_id": str(internal_order["id"]),
                "inventory_ids": inventory_ids,
            }


async def _zero_shopify_for_ebay_sale(pool: Any, inventory_ids: list[str], *, channel: str = "EBAY") -> None:
    """Take sold items off Shopify after a sale on another channel, and verify it.

    One code path for every non-Shopify channel: an eBay sale (the default) and
    a Whatnot sale (``channel="WHATNOT"``, from ``whatnot_sales``).
    """

    # The database function that says what Shopify should show after a sale on
    # each other channel, and the idempotency-key prefix of the Shopify write.
    target_sql, key_prefix = {
        "EBAY": ("select tcg.shopify_stock_after_ebay_sale($1)", "ebay-sale"),
        "WHATNOT": ("select tcg.shopify_stock_after_whatnot_sale($1)", "whatnot-sale"),
    }[channel]
    if not inventory_ids:
        return
    async with pool.acquire() as connection:
        rows = await connection.fetch(
            """
            select id, inventory_id, shopify_product_gid, shopify_variant_gid,
                   shopify_inventory_item_gid, shopify_location_gid
            from tcg.shopify_inventory_links
            where inventory_id=any($1::uuid[])
              and not test_mode
              and shopify_product_gid is not null
              and shopify_inventory_item_gid is not null
              and shopify_location_gid is not null
            """,
            inventory_ids,
        )
    if not rows:
        return
    settings = get_settings()
    client = _shopify_client(settings)
    if client is None:
        raise ShopifyApiError("Shopify connection is missing while another channel's stock is live")
    for row in rows:
        async with pool.acquire() as connection:
            target = await connection.fetchval(target_sql, row['id'])
        if isinstance(target, str):
            target = json.loads(target)
        quantity = int(target['quantity'])
        status = target['status']
        key = f"{key_prefix}-{str(row['inventory_id'])}-{quantity}"
        await client.set_inventory_quantity(
            inventory_item_id=str(row["shopify_inventory_item_gid"]),
            location_id=str(row["shopify_location_gid"]),
            quantity=quantity,
            idempotency_key=key,
        )
        await client.set_product_status(
            product_id=str(row["shopify_product_gid"]),
            status=status,
        )
        snapshot = await client.get_product_snapshot(str(row["shopify_product_gid"]))
        variants = snapshot.get("variants", {}).get("nodes", [])
        exact = [variant for variant in variants if variant.get('id') == row['shopify_variant_gid']]
        verified_quantity = exact[0].get('inventoryQuantity') if len(exact) == 1 else None
        if snapshot.get("status") != status or verified_quantity != quantity:
            raise ShopifyApiError("Shopify cross-channel stock removal could not be verified")


@router.post(
    "/listings/{inventory_id}/end",
    dependencies=[Depends(require_platform_admin_request)],
)
async def end_ebay_listing(
    inventory_id: UUID,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict[str, Any]:
    """End one live eBay listing; the card stays for sale on Shopify.

    Uses the same verified withdrawal as cross-channel sales (eBay is re-read
    to confirm the offer is no longer published) and records OWNER_ENDED, so
    the listing is never restored automatically.
    """

    pool = request.app.state.db_pool
    async with user_connection(pool, user.user_id, request.state.request_id) as connection:
        owner = await _owner(connection)
        link = await connection.fetchrow(
            "select id, state from tcg.ebay_inventory_links where inventory_id=$1 and owner_id=$2",
            inventory_id, owner["id"],
        )
    if link is None:
        raise HTTPException(status_code=404, detail="No eBay listing for this item")
    if link["state"] not in {"LIVE", "ERROR"}:
        return {"inventory_id": str(inventory_id), "state": link["state"], "idempotent": True}
    try:
        await withdraw_ebay_for_inventory(pool, [str(inventory_id)], reason="OWNER_ENDED")
    except EbaySellApiError as exc:
        raise HTTPException(
            status_code=502 if getattr(exc, "retryable", False) else 409,
            detail=getattr(exc, "detail", str(exc)),
        ) from exc
    async with user_connection(pool, user.user_id, request.state.request_id) as connection:
        state = await connection.fetchval(
            "select state from tcg.ebay_inventory_links where id=$1", link["id"]
        )
    return {"inventory_id": str(inventory_id), "state": state}


class EbayRepriceRequest(BaseModel):
    limit: int = Field(default=25, ge=1, le=50)
    dry_run: bool = False


def _offer_price_minor(offer: dict[str, Any]) -> int | None:
    value = ((offer.get("pricingSummary") or {}).get("price") or {}).get("value")
    try:
        return int((Decimal(str(value)) * 100).to_integral_value(ROUND_HALF_UP))
    except (InvalidOperation, ValueError, TypeError):
        return None


@router.post("/reprice", dependencies=[Depends(require_platform_admin_request)])
async def reprice_live_ebay_listings(
    payload: EbayRepriceRequest,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict[str, Any]:
    """Move live eBay prices to the current fee-covering eBay price, in batches.

    Revising a fixed-price listing's price adds no listing fee. The offer is
    re-read from eBay first so its live quantity is kept as eBay has it (a
    sale in flight is never re-stocked), and the new price is read back from
    eBay before the link records it. Sold or withdrawn listings are skipped.
    """

    settings = get_settings()
    pool = request.app.state.db_pool
    async with user_connection(pool, user.user_id, request.state.request_id) as connection:
        owner = await _owner(connection)
        rows = await connection.fetch(
            """
            select l.id, l.version, l.offer_id, l.sku, l.listed_price_minor,
                   i.store_price_minor
            from tcg.ebay_inventory_links l
            join tcg.inventory_items i on i.id=l.inventory_id
            where l.owner_id=$1 and l.state='LIVE' and l.offer_id is not null
            order by l.published_at, l.id
            """,
            owner["id"],
        )
    pending: list[tuple[Any, int]] = []
    for row in rows:
        try:
            target = _ebay_listing_price(int(row["store_price_minor"]), settings)
        except (TypeError, ValueError):
            continue
        if target != int(row["listed_price_minor"]):
            pending.append((row, target))
    batch = pending[: payload.limit]
    result: dict[str, Any] = {
        "live": len(rows),
        "needs_change": len(pending),
        "dry_run": payload.dry_run,
        "revised": [],
        "skipped": [],
        "errors": [],
        "remaining": len(pending) - len(batch),
    }
    if payload.dry_run:
        result["preview"] = [
            {"sku": row["sku"], "from_minor": int(row["listed_price_minor"]), "to_minor": target}
            for row, target in batch
        ]
        result["remaining"] = len(pending)
        return result
    if not batch:
        return result

    effective = await load_effective_seller_config(pool, settings, owner_id=owner["id"])
    missing = _seller_publish_missing(settings, effective, include_publish_gate=False)
    if missing:
        raise HTTPException(
            status_code=409,
            detail={"message": "eBay seller connection is not ready", "missing": missing},
        )
    client, effective = await seller_client(pool, settings, owner_id=owner["id"])
    for row, target in batch:
        offer_id = str(row["offer_id"])
        try:
            offer = await client.get_offer(offer_id)
            if not _offer_is_live(offer) or int(offer.get("availableQuantity") or 0) < 1:
                result["skipped"].append({"sku": row["sku"], "reason": "not live on eBay"})
                continue
            body = {
                key: value for key, value in offer.items()
                if key not in {"offerId", "status", "listing", "listingId", "warnings"}
            }
            body["pricingSummary"] = {
                **(offer.get("pricingSummary") or {}),
                "price": {"currency": "GBP", "value": _money_value(target)},
            }
            await client.update_offer(offer_id, body)
            verified = await client.get_offer(offer_id)
            if not _offer_is_live(verified) or _offer_price_minor(verified) != target:
                raise EbaySellApiError("eBay price revision could not be verified")
        except (EbaySellApiError, ValueError) as exc:
            result["errors"].append(
                {"sku": row["sku"], "error": str(getattr(exc, "detail", exc))[:200]}
            )
            continue
        async with user_connection(pool, user.user_id, request.state.request_id) as connection:
            updated = await connection.fetchrow(
                """
                update tcg.ebay_inventory_links
                set listed_price_minor=$3, markup_bps=$4,
                    last_verified_at=clock_timestamp(),
                    version=version+1, updated_at=clock_timestamp()
                where id=$1 and version=$2 and state='LIVE'
                returning id
                """,
                row["id"], row["version"], target, settings.ebay_price_markup_bps,
            )
            if updated is None:
                result["errors"].append(
                    {"sku": row["sku"], "error": "listing changed during revision; eBay price was revised"}
                )
                continue
            await connection.execute(
                """
                insert into tcg.marketplace_audit_events(
                  owner_id, actor_user_id, action, entity_type, entity_id, old_values, new_values, notes
                ) values ($1,$2,'EBAY_PRICE_REVISED','EBAY_INVENTORY_LINK',$3,$4::jsonb,$5::jsonb,$6)
                """,
                owner["id"], user.user_id, row["id"],
                json.dumps({"price_minor": int(row["listed_price_minor"])}),
                json.dumps({"price_minor": target}),
                "eBay price moved to the fee-covering price; verified by eBay read-back",
            )
        result["revised"].append(
            {"sku": row["sku"], "from_minor": int(row["listed_price_minor"]), "to_minor": target}
        )
    return result


@router.get("/order-notifications")
async def verify_ebay_order_notification_endpoint(
    challenge_code: str = Query(min_length=1, max_length=512),
) -> dict[str, str]:
    """Answer eBay's destination ownership challenge for order notifications."""

    settings = get_settings()
    token, endpoint = _notification_callback_settings(settings)
    digest = hashlib.sha256(
        f"{challenge_code}{token}{endpoint}".encode("utf-8")
    ).hexdigest()
    return {"challengeResponse": digest}


@router.post("/order-notifications", status_code=204)
async def ebay_order_notification(
    request: Request,
    x_ebay_signature: str | None = Header(default=None, alias="X-EBAY-SIGNATURE"),
) -> Response:
    settings = get_settings()
    _notification_callback_settings(settings)
    if not settings.ebay_client_id or not settings.ebay_client_secret:
        raise HTTPException(status_code=503, detail="eBay application credentials are missing")
    body = await request.body()
    if not body or len(body) > MAX_NOTIFICATION_BYTES:
        raise HTTPException(status_code=413, detail="Invalid eBay notification size")
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail="Invalid eBay notification JSON") from exc
    if not isinstance(payload, dict) or not x_ebay_signature:
        raise HTTPException(status_code=401, detail="Missing eBay notification signature")
    notification_id, topic = _notification_identity(payload)
    order_id = _notification_order_id(payload)

    try:
        client, _ = await seller_client(request.app.state.db_pool, settings)
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(
            status_code=503,
            detail="eBay seller authorisation is missing",
        ) from exc
    try:
        kid, _ = _decode_signature_header(x_ebay_signature)
        key = await client.get_public_key(kid)
    except (ValueError, EbaySellApiError) as exc:
        raise HTTPException(status_code=401, detail="eBay notification signature cannot be verified") from exc
    if not verify_ebay_notification_signature(payload, x_ebay_signature, key):
        raise HTTPException(status_code=401, detail="Invalid eBay notification signature")

    payload_hash = hashlib.sha256(body).hexdigest()
    async with request.app.state.db_pool.acquire() as connection:
        existing = await connection.fetchrow(
            "select payload_sha256,status from tcg.ebay_webhook_events where notification_id=$1",
            notification_id,
        )
        if existing:
            if existing["payload_sha256"] != payload_hash:
                raise HTTPException(status_code=409, detail="eBay notification ID payload mismatch")
            if existing["status"] == "PROCESSED":
                return Response(status_code=204)
            await connection.execute(
                """
                update tcg.ebay_webhook_events
                set status='RECEIVED', last_error_code=null, received_at=clock_timestamp()
                where notification_id=$1
                """,
                notification_id,
            )
        else:
            await connection.execute(
                """
                insert into tcg.ebay_webhook_events(
                  notification_id,topic,order_id,payload_sha256,status
                ) values ($1,$2,$3,$4,'RECEIVED')
                """,
                notification_id, topic, order_id, payload_hash,
            )

    try:
        order = await client.get_order(order_id)
        result = await _record_ebay_order(request.app.state.db_pool, order)
        await _flag_unmanaged_ebay_lines(request.app.state.db_pool, order_id, result)
        await _zero_shopify_for_ebay_sale(
            request.app.state.db_pool, result["inventory_ids"]
        )
    except EbayChannelConflict as exc:
        async with request.app.state.db_pool.acquire() as connection:
            await connection.execute(
                """
                update tcg.ebay_inventory_links
                set state='ERROR', last_error_code=$2,
                    version=version+1, updated_at=clock_timestamp()
                where id=$1
                """,
                exc.link_id, f"CHANNEL_CONFLICT_{exc.status}"[:120],
            )
            await connection.execute(
                """
                update tcg.ebay_webhook_events
                set status='FAILED', last_error_code='CHANNEL_CONFLICT',
                    processed_at=clock_timestamp()
                where notification_id=$1
                """,
                notification_id,
            )
        # The buyer has paid on eBay for a card that is gone: a person must act.
        await raise_channel_alert(
            request.app.state.db_pool, EBAY_ORDER_CONFLICT, order_id,
            metadata={"state": str(exc.status)[:60]})
        raise HTTPException(
            status_code=409,
            detail="eBay order conflicts with an already reserved or sold physical item; Action Required",
        ) from exc
    except (EbaySellApiError, ShopifyApiError, ValueError, asyncpg.PostgresError) as exc:
        async with request.app.state.db_pool.acquire() as connection:
            await connection.execute(
                """
                update tcg.ebay_webhook_events
                set status='FAILED', last_error_code=$2, processed_at=clock_timestamp()
                where notification_id=$1
                """,
                notification_id, exc.__class__.__name__[:120],
            )
        # eBay sends the notification again after a non-2xx answer and the
        # replay finishes the same idempotent steps. Tell the founder too, so
        # a card is never left for sale on Shopify without anyone knowing.
        if isinstance(exc, ShopifyApiError):
            await raise_channel_alert(request.app.state.db_pool, EBAY_SALE_SHOPIFY_NOT_UPDATED, order_id)
        elif isinstance(exc, (ValueError, asyncpg.PostgresError)):
            await raise_channel_alert(request.app.state.db_pool, EBAY_ORDER_NOT_RECORDED, order_id)
        if isinstance(exc, asyncpg.PostgresError):
            logger.error("EBAY_ORDER_DATABASE_ERROR order=%s type=%s", order_id, type(exc).__name__)
            raise HTTPException(status_code=502, detail="eBay order could not be recorded") from exc
        raise HTTPException(
            status_code=502 if getattr(exc, "retryable", False) else 409,
            detail=str(getattr(exc, "detail", str(exc))),
        ) from exc

    async with request.app.state.db_pool.acquire() as connection:
        await connection.execute(
            """
            update tcg.ebay_webhook_events
            set status='PROCESSED', processed_at=clock_timestamp(), last_error_code=null
            where notification_id=$1
            """,
            notification_id,
        )
    if existing:
        # This notification failed before and has now gone through.
        for code in (EBAY_SALE_SHOPIFY_NOT_UPDATED, EBAY_ORDER_NOT_RECORDED):
            await clear_channel_alert(request.app.state.db_pool, code, order_id)
    # The card is sold: take it off Whatnot too. No call and no query while the
    # Whatnot stock switch is off; a failure alerts the founder, is retried by
    # the Whatnot reconciliation pass, and never fails this notification (the
    # eBay sale and Shopify are already settled).
    from .whatnot_sales import withdraw_whatnot_after_sale_elsewhere

    await withdraw_whatnot_after_sale_elsewhere(
        request.app.state.db_pool, result["inventory_ids"], reason="EBAY_SOLD")
    # The sale and both channels' stock are settled. Recording eBay's fee is
    # best effort here (never fails the notification); the hourly pass in
    # ebay_fees fills in any fee eBay had not worked out yet.
    await record_fee_after_notification(request.app.state.db_pool, result, order)
    # A replayed (or late) notification can show a refund or cancellation:
    # record it for every card on the order (best effort; the daily re-read
    # in ebay_fees does the same and alerts the founder if it cannot).
    await record_refunds_after_notification(request.app.state.db_pool, result, order)
    return Response(status_code=204)
