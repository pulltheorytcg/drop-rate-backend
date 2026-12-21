from __future__ import annotations

import re

from typing import Any, Mapping
from urllib.parse import urlsplit

from .language import clean_language
from .scan_photo_rule import is_scan_photo


DEFAULT_PHYSICAL_PHOTO_THRESHOLD_MINOR = 5_000

STOREFRONT_ALLOWED = "STOREFRONT_ALLOWED"
MARKETPLACE_NATIVE_ONLY = "MARKETPLACE_NATIVE_ONLY"
INTERNAL_REFERENCE_ONLY = "INTERNAL_REFERENCE_ONLY"
FIRST_PARTY_CAPTURE = "FIRST_PARTY_CAPTURE"

RIGHTS_TIERS = {
    STOREFRONT_ALLOWED,
    MARKETPLACE_NATIVE_ONLY,
    INTERNAL_REFERENCE_ONLY,
    FIRST_PARTY_CAPTURE,
}


def _text(value: object) -> str:
    return " ".join(str(value or "").strip().split())


def _norm(value: object) -> str:
    return _text(value).casefold()


def _language(value: object) -> str:
    return clean_language(value) or ""


def _int_value(value: object) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def stock_images_only() -> bool:
    import os
    return os.getenv("TCG_LISTING_STOCK_IMAGES_ONLY", "true").strip().lower() != "false"


def physical_photo_policy(
    item: Mapping[str, Any],
    *,
    threshold_minor: int = DEFAULT_PHYSICAL_PHOTO_THRESHOLD_MINOR,
) -> dict[str, Any]:
    """Return the deterministic physical-photo rule for one inventory item.

    AI is deliberately absent from this decision. The rule is based only on
    stored inventory facts and a configured GBP-minor-unit threshold.
    """

    if threshold_minor < 100:
        raise ValueError("Physical-photo threshold must be at least £1.00")

    product_type = _text(item.get("product_type"))
    if product_type == "SEALED" and _text(item.get("seal_status")) == "SEALED" and item.get("identity_confirmed") is True:
        return {
            "mediaPolicy": "CANONICAL_STOREFRONT_ALLOWED",
            "physicalPhotosRequired": False, "requiredSides": ["FRONT"],
            "reasons": [], "thresholdMinor": threshold_minor,
        }
    if product_type in {"SEALED", "COLLECTION"}:
        return {
            "mediaPolicy": "PHYSICAL_ITEM_REQUIRED",
            "physicalPhotosRequired": True,
            "requiredSides": ["FRONT"],
            "captureContext": "SEALED_PRODUCT",
            "reasons": ["sealed product requires exact packaging photo"],
            "thresholdMinor": threshold_minor,
        }
    if product_type == "COMIC":
        # Cover variants/printings and copy-specific condition must not inherit
        # a generic publisher cover, even when that image can be displayed in
        # the private catalogue. Slabbed comics also need a physical back.
        graded = bool(_text(item.get("grading_company")) and _text(item.get("grade")))
        return {
            "mediaPolicy": "PHYSICAL_ITEM_REQUIRED",
            "physicalPhotosRequired": True,
            "requiredSides": ["FRONT", "BACK"] if graded else ["FRONT"],
            # Until the media registry has a dedicated book capture context,
            # use its permitted raw-item context (the copy photo still gates).
            "captureContext": "GRADED_SLAB" if graded else "RAW_UNSLEEVED",
            "reasons": ["comic printing and copy-specific condition require physical photography"],
            "thresholdMinor": threshold_minor,
        }
    if product_type != "CARD":
        return {
            "mediaPolicy": "CANONICAL_STOREFRONT_ALLOWED",
            "physicalPhotosRequired": False,
            "requiredSides": ["FRONT"],
            "reasons": [],
            "thresholdMinor": threshold_minor,
        }

    reasons: list[str] = []
    graded = bool(
        _text(item.get("grading_company"))
        and _text(item.get("grade"))
    )
    if graded:
        reasons.append("graded card")

    values = [
        _int_value(item.get("store_price_minor")),
        _int_value(item.get("market_value_minor")),
        _int_value(item.get("recommended_retail_minor")),
    ]
    known_values = [value for value in values if value is not None]
    # Owner rule 29 Nov 2026: a raw card's listing always shows the stock
    # picture, never the scan, whatever it is worth. Slabs, worn copies and
    # unconfirmed cards keep their own-photo rule. Set
    # TCG_LISTING_STOCK_IMAGES_ONLY=false to bring the value rule back.
    if (known_values and max(known_values) >= threshold_minor
            and (graded or not stock_images_only())):
        reasons.append(f"value at or above £{threshold_minor / 100:.2f}")

    condition = _text(item.get("condition"))
    if condition and condition != "Near Mint" and not graded:
        reasons.append("condition-specific raw card")

    review_status = _text(item.get("condition_review_status"))
    if review_status in {
        "NEEDS_REVIEW",
        "NEEDS_RESHOOT",
        "REJECTED_BELOW_NEAR_MINT",
    }:
        reasons.append(f"condition exception: {review_status}")

    if item.get("identity_confirmed") is False:
        reasons.append("identity not confirmed")

    reasons = list(dict.fromkeys(reasons))
    required = bool(reasons)
    return {
        "mediaPolicy": (
            "PHYSICAL_ITEM_REQUIRED"
            if required
            else "CANONICAL_STOREFRONT_ALLOWED"
        ),
        "physicalPhotosRequired": required,
        "reasons": reasons,
        "requiredSides": ["FRONT", "BACK"] if required else ["FRONT"],
        "thresholdMinor": threshold_minor,
    }


def _base_ready(asset: Mapping[str, Any]) -> bool:
    return (
        _text(asset.get("approval_status")) == "APPROVED"
        and _text(asset.get("rights_status")) == "VERIFIED"
        and _text(asset.get("source_status") or "ACTIVE") == "ACTIVE"
        and not asset.get("revoked_at")
        and _text(asset.get("media_kind") or "IMAGE") == "IMAGE"
        and _text(asset.get("shopify_file_status")) == "READY"
        and bool(_text(asset.get("shopify_file_gid")))
    )


def _sort_key(asset: Mapping[str, Any]) -> tuple[str, str, str]:
    return (
        _text(asset.get("approved_at")),
        _text(asset.get("created_at")),
        _text(asset.get("id")),
    )


def _latest_by_side(
    assets: list[Mapping[str, Any]],
) -> dict[str, Mapping[str, Any]]:
    result: dict[str, Mapping[str, Any]] = {}
    for side in ("FRONT", "BACK", "OTHER"):
        choices = [asset for asset in assets if _text(asset.get("side")) == side]
        if choices:
            result[side] = max(choices, key=_sort_key)
    return result


def _inventory_capture_candidates(
    item: Mapping[str, Any],
    assets: list[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    inventory_id = _text(item.get("id"))
    product_type = _text(item.get("product_type"))
    candidates = [
        asset
        for asset in assets
        if _base_ready(asset)
        and _text(asset.get("scope")) == "INVENTORY_ITEM"
        and _text(asset.get("inventory_id")) == inventory_id
        and _text(asset.get("rights_tier")) == FIRST_PARTY_CAPTURE
        # Owner rule 21 Dec 2026: a scan photo is never a listing picture.
        and not is_scan_photo(asset)
    ]
    if product_type in {"CARD", "COMIC"} and _text(item.get("grading_company")) and _text(item.get("grade")):
        # Raw-card/reference captures cannot prove the photographed graded slab.
        # Filter before latest-by-side selection so stale-context photos cannot
        # displace eligible slab captures for the same physical copy.
        return [asset for asset in candidates
                if _text(asset.get("capture_context")) == "GRADED_SLAB"]
    if product_type in {"SEALED", "COLLECTION"}:
        return [
            asset
            for asset in candidates
            if _text(asset.get("capture_context")) == "SEALED_PRODUCT"
        ]
    return candidates


OFFICIAL_GRADER_PHOTO = "OFFICIAL_GRADER_PHOTO"
_GRADER_PHOTO_PROVIDERS = frozenset({"PSA", "ACE"})


def grader_listing_photos(
    item: Mapping[str, Any],
    assets: list[Mapping[str, Any]],
) -> dict[str, Mapping[str, Any]]:
    """The grader's own photos of this exact slab that may be its listing pictures, by side.

    Owner decision 5 Dec 2026: for a PSA or ACE slab, the grader's photo (saved only when the grader's
    verified record matched the chosen card, slab_official_photo.py) is the first listing picture. It
    must be this item's own row, for this item's grader and certificate, STOREFRONT_ALLOWED and ready
    in Shopify. Never a scan: the database accepts only the grader's own image URL for such a row.
    """
    if _text(item.get("product_type")) != "CARD" or not (_text(item.get("grading_company")) and _text(item.get("grade"))):
        return {}
    provider = _text(item.get("grading_company")).upper()
    certificate = re.sub(r"[\s-]+", "", _text(item.get("certificate_number")))
    inventory_id = _text(item.get("id"))
    if provider not in _GRADER_PHOTO_PROVIDERS or len(certificate) < 6 or not inventory_id:
        return {}
    return _latest_by_side([
        asset for asset in assets
        if _base_ready(asset)
        and _text(asset.get("scope")) == "INVENTORY_ITEM"
        and _text(asset.get("inventory_id")) == inventory_id
        and _text(asset.get("source_type")) == "OFFICIAL_PROVIDER"
        and _text(asset.get("rights_tier")) == STOREFRONT_ALLOWED
        and _text(asset.get("capture_context")) == "GRADED_SLAB"
        and _text(asset.get("source_provider")).upper() == provider
        and certificate in _text(asset.get("provider_asset_id"))
        and _text(asset.get("side")) in {"FRONT", "BACK"}
    ])


def _slab_photo_rule_only(policy: Mapping[str, Any]) -> bool:
    """The photo rule applies only because this is a slab (and its value): a grader photo can meet it."""
    return all(reason == "graded card" or str(reason).startswith("value at or above")
               for reason in policy.get("reasons") or [])


def _physical_photo_diagnostics(item, assets):
    """Explain existing technical/permission gates without a publisher-copyright veto."""
    reasons = []
    for asset in assets:
        if (_text(asset.get("scope")) != "INVENTORY_ITEM"
                or not _text(item.get("id"))
                or _text(asset.get("inventory_id")) != _text(item.get("id"))):
            continue
        if _text(asset.get("rights_tier")) != FIRST_PARTY_CAPTURE:
            reasons.append("reference-only or third-party media is not a first-party product photograph")
        elif _text(asset.get("rights_status")) != "VERIFIED":
            reasons.append("photographer/source permission for this product photograph is not verified")
        if asset.get("revoked_at") or _text(asset.get("source_status") or "ACTIVE") != "ACTIVE":
            reasons.append("product photograph source is inactive or revoked")
        if _text(asset.get("approval_status")) != "APPROVED":
            reasons.append("product photograph has not passed internal media approval")
        if _text(asset.get("media_kind") or "IMAGE") != "IMAGE":
            reasons.append("submitted product media is not an image")
        if (_text(asset.get("shopify_file_status")) != "READY"
                or not _text(asset.get("shopify_file_gid"))):
            reasons.append("product photograph has not completed Shopify file processing")
        if (_text(item.get("product_type")) in {"SEALED", "COLLECTION"}
                and _text(asset.get("capture_context")) != "SEALED_PRODUCT"):
            reasons.append("product photograph does not show the required sealed-product context")
    return list(dict.fromkeys(reasons))


def _canonical_scope(item: Mapping[str, Any]) -> str:
    return (
        "CANONICAL_CARD"
        if _text(item.get("product_type")) == "CARD"
        else "CANONICAL_PRODUCT"
    )


def _canonical_match_reason(
    item: Mapping[str, Any],
    asset: Mapping[str, Any],
) -> str | None:
    expected_scope = _canonical_scope(item)
    if _text(asset.get("scope")) != expected_scope:
        return "not canonical media"
    if _text(asset.get("catalogue_id")) != _text(item.get("catalogue_id")):
        return "canonical product identity mismatch"
    if _text(asset.get("rights_tier")) != STOREFRONT_ALLOWED:
        return "canonical media rights tier is not storefront allowed"
    if _text(asset.get("source_status") or "ACTIVE") != "ACTIVE" or asset.get("revoked_at"):
        return "canonical media source is inactive or revoked"
    if (
        _text(asset.get("approval_status")) != "APPROVED"
        or _text(asset.get("rights_status")) != "VERIFIED"
    ):
        return "canonical media is not rights-approved"
    if _text(asset.get("media_kind") or "IMAGE") != "IMAGE":
        return "canonical media is not an image"
    if (
        _text(asset.get("shopify_file_status")) != "READY"
        or not _text(asset.get("shopify_file_gid"))
    ):
        return "canonical media is not ready in Shopify"

    expected_language = _language(
        item.get("language") or item.get("catalogue_language")
    )
    asset_language = _language(asset.get("media_language"))
    if not expected_language:
        return "canonical media blocked until product language/region is verified"
    if asset_language != expected_language:
        return "canonical media language mismatch"

    expected_variant = _norm(item.get("variant"))
    asset_variant = _norm(asset.get("media_variant"))
    if asset_variant != expected_variant:
        return "canonical media variant mismatch"

    if not (
        _text(asset.get("rights_basis"))
        or _text(asset.get("permission_evidence_url"))
    ):
        return "canonical media permission evidence is missing"
    return None


def _canonical_candidates(
    item: Mapping[str, Any],
    assets: list[Mapping[str, Any]],
) -> tuple[list[Mapping[str, Any]], list[str]]:
    matches: list[Mapping[str, Any]] = []
    diagnostics: list[str] = []
    catalogue_id = _text(item.get("catalogue_id"))
    expected_scope = _canonical_scope(item)
    for asset in assets:
        if _text(asset.get("scope")) != expected_scope:
            continue
        if _text(asset.get("catalogue_id")) != catalogue_id:
            continue
        reason = _canonical_match_reason(item, asset)
        if reason is None:
            matches.append(asset)
        else:
            diagnostics.append(reason)
    return matches, list(dict.fromkeys(diagnostics))


def _selected_summary(asset: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": asset.get("id"),
        "scope": asset.get("scope"),
        "side": asset.get("side"),
        "rightsTier": asset.get("rights_tier"),
        "sourceProvider": asset.get("source_provider"),
        "sourceReference": asset.get("source_reference"),
        "sourceUrl": asset.get("public_source_url"),
        "shopifyCdnUrl": asset.get("shopify_cdn_url"),
        "mediaLanguage": asset.get("media_language"),
        "mediaVariant": asset.get("media_variant"),
        "captureContext": asset.get("capture_context"),
        "shopifyFileId": asset.get("shopify_file_gid"),
    }


def resolve_storefront_media(
    item: Mapping[str, Any],
    assets: list[Mapping[str, Any]],
    *,
    threshold_minor: int = DEFAULT_PHYSICAL_PHOTO_THRESHOLD_MINOR,
) -> dict[str, Any]:
    """Resolve the exact storefront media for an inventory item, fail closed.

    Priority:
      1. copy-specific first-party front/back where mandatory (graded, high-risk);
      2. otherwise an approved first-party photograph of the exact physical item;
      3. exact STOREFRONT_ALLOWED catalogue art where policy permits, or Action Required.

    Captured scan evidence remains on the physical inventory item regardless
    of which eligible image is chosen as the Shopify listing's primary image.
    """

    policy = physical_photo_policy(item, threshold_minor=threshold_minor)
    physical = _latest_by_side(_inventory_capture_candidates(item, assets))
    physical_front = physical.get("FRONT")
    physical_back = physical.get("BACK")
    # First-party resale photos take priority; catalogue reuse retains its
    # separate exact-identity and permission checks.
    canonical_matches, canonical_diagnostics = _canonical_candidates(item, assets)
    canonical = _latest_by_side(canonical_matches)
    canonical_front = canonical.get("FRONT")

    selected: list[Mapping[str, Any]] = []
    blockers: list[str] = []
    source = "NONE"
    rights_tier: str | None = None
    selection_reason = ""

    grader = grader_listing_photos(item, assets) if policy["physicalPhotosRequired"] else {}
    if grader.get("FRONT") is not None and _slab_photo_rule_only(policy):
        # Owner decision 5 Dec 2026: the grader's photo of this slab first, the stock card picture
        # second, then the grader's back and any photos the seller took of the slab.
        ordered = [grader["FRONT"], canonical_front, grader.get("BACK"), physical_front, physical_back]
        selected = []
        for asset in ordered:
            if asset is not None and all(asset is not chosen for chosen in selected):
                selected.append(asset)
        source = OFFICIAL_GRADER_PHOTO
        rights_tier = STOREFRONT_ALLOWED
        selection_reason = (
            "The grader's own photo of this slab is the first listing picture (its verified certificate "
            "record matched this card), with the stock card picture second."
        )
    elif policy["physicalPhotosRequired"]:
        required_sides = list(policy.get("requiredSides") or ["FRONT", "BACK"])
        by_side = {"FRONT": physical_front, "BACK": physical_back}
        for required_side in required_sides:
            if by_side.get(required_side) is None:
                blockers.append(
                    f"approved first-party physical {required_side.casefold()} image"
                )

        for required_side in required_sides:
            asset = by_side.get(required_side)
            if asset is not None and not _text(asset.get("capture_context")):
                blockers.append(
                    f"capture context for physical-item {required_side.casefold()} image"
                )

        if not blockers:
            selected = [
                by_side[side]
                for side in required_sides
                if by_side.get(side) is not None
            ]
            source = FIRST_PARTY_CAPTURE
            rights_tier = FIRST_PARTY_CAPTURE
            selection_reason = (
                "Exact first-party media selected because physical photos are "
                "mandatory for this inventory item."
            )
    elif physical_front is not None:
        selected = [physical_front]
        if physical_back is not None:
            selected.append(physical_back)
        source = FIRST_PARTY_CAPTURE
        rights_tier = FIRST_PARTY_CAPTURE
        selection_reason = (
            "Approved first-party photograph of this exact physical item "
            "takes priority over reusable catalogue artwork."
        )
    elif canonical_front is None:
        blockers.append("exact storefront-allowed canonical front image")
        blockers.extend(canonical_diagnostics)
    else:
        # Catalogue fallback retains its own identity/permission requirements.
        selected = [canonical_front]
        if canonical.get("BACK") is not None:
            selected.append(canonical["BACK"])
        source = "CANONICAL_STOREFRONT"
        rights_tier = STOREFRONT_ALLOWED
        selection_reason = (
            "No physical photos are required by policy; exact canonical "
            "media with verified storefront rights was selected."
        )

    if blockers:
        blockers.extend(_physical_photo_diagnostics(item, assets))
    blockers = list(dict.fromkeys(blockers))
    file_ids = [
        _text(asset.get("shopify_file_gid"))
        for asset in selected
        if _text(asset.get("shopify_file_gid"))
    ]
    return {
        **policy,
        "complete": not blockers,
        "blockers": blockers,
        "approvedMediaCount": len(selected),
        "shopifyFileIds": list(dict.fromkeys(file_ids)),
        "resolutionSource": source,
        "rightsTier": rights_tier,
        "selectionReason": selection_reason,
        "selectedMedia": [_selected_summary(asset) for asset in selected],
        "actionRequiredReason": blockers[0] if blockers else None,
    }


# New channels add an adapter here, not a new source-of-truth or a copied
# ownership/rights policy. WHATNOT is intentionally non-publishing until the
# seller account, listing API, and platform-specific media policy are verified.
MEDIA_CHANNELS = frozenset({"DROP_RATE", "SHOPIFY", "EBAY", "WHATNOT"})
MEDIA_PURPOSES = frozenset({"DISPLAY", "LISTING"})
_FIRST_PARTY_SOURCES = frozenset({"FOUNDER_UPLOAD", "CONSIGNOR_UPLOAD"})


def _channel_image_url(value: object) -> str | None:
    """Only already-synced HTTPS Shopify media can be sent to eBay today."""
    candidate = _text(value)
    if not candidate:
        return None
    try:
        parsed = urlsplit(candidate)
        host = (parsed.hostname or "").lower().rstrip(".")
        if (
            parsed.scheme != "https"
            or parsed.port not in (None, 443)
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
            or host not in {"cdn.shopify.com"}
            and not host.endswith((".shopifycdn.com", ".shopifycdn.net"))
        ):
            return None
    except ValueError:
        return None
    return candidate


def _ebay_physical_candidates(
    item: Mapping[str, Any],
    assets: list[Mapping[str, Any]],
) -> dict[str, Mapping[str, Any]]:
    """Select the exact owner's approved physical photos, never catalogue art.

    The caller's SQL/RLS must additionally bind the authenticated owner. This
    deterministic second check prevents a broader future asset query from
    silently reusing another owner's photograph.
    """
    inventory_id = _text(item.get("id"))
    owner_id = _text(item.get("owner_id"))
    if not inventory_id or not owner_id:
        return {}
    graded = bool(_text(item.get("grading_company")) or _text(item.get("grade")))
    ready = [
        asset for asset in assets
        if _text(asset.get("scope")) == "INVENTORY_ITEM"
        and _text(asset.get("inventory_id")) == inventory_id
        and _text(asset.get("owner_id")) == owner_id
        and _text(asset.get("source_type")) in _FIRST_PARTY_SOURCES
        and not is_scan_photo(asset)
        and _text(asset.get("rights_tier")) == FIRST_PARTY_CAPTURE
        and _text(asset.get("media_kind")) == "IMAGE"
        and _text(asset.get("side")) in {"FRONT", "BACK"}
        and _text(asset.get("approval_status")) == "APPROVED"
        and _text(asset.get("rights_status")) == "VERIFIED"
        and _text(asset.get("source_status")) == "ACTIVE"
        and not asset.get("revoked_at")
        and _text(asset.get("shopify_file_status")) == "READY"
        and _channel_image_url(asset.get("shopify_cdn_url")) is not None
        and (not graded or _text(asset.get("capture_context")) == "GRADED_SLAB")
    ]
    return _latest_by_side(ready)


def resolve_media(
    item: Mapping[str, Any],
    assets: list[Mapping[str, Any]],
    *,
    channel: str,
    purpose: str = "LISTING",
    threshold_minor: int = DEFAULT_PHYSICAL_PHOTO_THRESHOLD_MINOR,
    whatnot_connected: bool = False,
) -> dict[str, Any]:
    """One auditable, read-only media decision for an owned physical item.

    DROP_RATE: signed-in own-item display; use existing approved media.
    SHOPIFY: approved owned-copy photo first, then permitted exact catalogue art.
    EBAY: GB used-card contract remains exact FIRST_PARTY_CAPTURE FRONT+BACK.
    WHATNOT: preview the decision, but never claim the channel can publish,
    unless the Whatnot adapter itself asks (``whatnot_connected=True``): then
    stock images only, exact STOREFRONT_ALLOWED catalogue art and never a scan
    or a photo of the copy; an item that must have its own photos is blocked.

    This function does NOT retrieve source images, approve rights, upload bytes,
    mutate ownership, or publish to any marketplace. Callers must apply owner
    authentication/RLS before passing physical inventory and media records.
    """
    channel = _text(channel).upper()
    purpose = _text(purpose).upper()
    if channel not in MEDIA_CHANNELS:
        raise ValueError("Unsupported media channel")
    if purpose not in MEDIA_PURPOSES:
        raise ValueError("Unsupported media purpose")

    graded_item = bool(_text(item.get("grading_company")) or _text(item.get("grade")))
    # Owner decision 5 Dec 2026: a slab with a ready grader photo lists on eBay with the same ordered
    # pictures as Shopify (grader photo, stock picture, ...). Without one, the physical-only rule below.
    grader_ready = graded_item and grader_listing_photos(item, assets).get("FRONT") is not None
    if channel == "EBAY" and (not graded_item or grader_ready):
        # Owner decision 29 Nov 2026: raw cards may list on eBay with the same
        # media Shopify uses (an approved photo of the exact copy first, else
        # exact STOREFRONT_ALLOWED catalogue art). The listing description says
        # when the photo is a stock image. Graded slabs stay physical-only below.
        # Keep eBay's second ownership check: a copy photo is only usable when
        # it belongs to this owner's exact inventory item; catalogue art keeps
        # its own exact-identity and rights checks inside the resolver.
        inventory_id = _text(item.get("id"))
        owner_id = _text(item.get("owner_id"))
        eligible = [
            asset for asset in assets
            if _text(asset.get("scope")) != "INVENTORY_ITEM"
            or (
                inventory_id and owner_id
                and _text(asset.get("inventory_id")) == inventory_id
                and _text(asset.get("owner_id")) == owner_id
                and (_text(asset.get("source_type")) in _FIRST_PARTY_SOURCES
                     or (grader_ready and _text(asset.get("source_type")) == "OFFICIAL_PROVIDER"
                         and _text(asset.get("capture_context")) == "GRADED_SLAB"))
            )
        ]
        storefront = resolve_storefront_media(
            item, eligible, threshold_minor=threshold_minor
        )
        result = {
            **storefront,
            "imageUrls": [
                url for asset in storefront["selectedMedia"]
                if (url := _channel_image_url(asset.get("shopifyCdnUrl")))
            ],
        }
        if storefront["complete"] and len(result["imageUrls"]) != len(storefront["selectedMedia"]):
            result["imageUrls"] = []
            result["selectedMedia"] = []
            result["complete"] = False
            result["blockers"] = ["Shopify-hosted HTTPS image for eBay"]
        result["stockImage"] = (
            result["complete"]
            and storefront["resolutionSource"] not in {FIRST_PARTY_CAPTURE, OFFICIAL_GRADER_PHOTO}
        )
    elif channel == "EBAY":
        by_side = _ebay_physical_candidates(item, assets)
        blockers = [
            "approved FRONT + BACK physical photos are required"
        ] if not all(side in by_side for side in ("FRONT", "BACK")) else []
        selected = [by_side[side] for side in ("FRONT", "BACK") if side in by_side]
        image_urls = [_channel_image_url(asset.get("shopify_cdn_url"))
                      for asset in selected]
        result = {
            "complete": not blockers,
            "blockers": blockers,
            "resolutionSource": FIRST_PARTY_CAPTURE if not blockers else "NONE",
            "rightsTier": FIRST_PARTY_CAPTURE if not blockers else None,
            "selectedMedia": [_selected_summary(asset) for asset in selected] if not blockers else [],
            "shopifyFileIds": [],
            "imageUrls": image_urls if not blockers else [],
            "physicalPhotosRequired": True,
            "requiredSides": ["FRONT", "BACK"],
            "selectionReason": (
                "eBay UK listing uses approved photographs of the actual physical item."
                if not blockers else "eBay physical front and back photo review required."
            ),
        }
    else:
        stock_only = channel == "WHATNOT" and whatnot_connected
        storefront = resolve_storefront_media(
            item,
            # Whatnot listings never see a scan or a photo of the physical copy.
            [asset for asset in assets if _text(asset.get("scope")) != "INVENTORY_ITEM"]
            if stock_only else assets,
            threshold_minor=threshold_minor,
        )
        result = {
            **storefront,
            "imageUrls": [
                url for asset in storefront["selectedMedia"]
                if (url := _channel_image_url(asset.get("shopifyCdnUrl")))
            ],
        }
        if stock_only:
            if result["complete"] and (
                storefront["resolutionSource"] == FIRST_PARTY_CAPTURE
                or not result["imageUrls"]
                or len(result["imageUrls"]) != len(storefront["selectedMedia"])
            ):
                result["complete"] = False
                result["blockers"] = ["Shopify-hosted HTTPS stock image for Whatnot"]
            if not result["complete"]:
                result["imageUrls"] = []
                result["selectedMedia"] = []
                result["shopifyFileIds"] = []
            result["stockImage"] = result["complete"]
        elif channel == "WHATNOT":
            # A future Whatnot adapter must explicitly enable its own channel.
            # A listing must never publish merely because Shopify is ready.
            result["complete"] = False
            result["blockers"] = list(dict.fromkeys([
                *result["blockers"], "WHATNOT_CHANNEL_NOT_CONNECTED"
            ]))
            result["imageUrls"] = []
            result["shopifyFileIds"] = []

    result["channel"] = channel
    result["purpose"] = purpose
    result["publishReady"] = bool(
        result["complete"] and purpose == "LISTING"
        and (channel in {"SHOPIFY", "EBAY"} or (channel == "WHATNOT" and whatnot_connected))
    )
    result["channelConnected"] = channel != "WHATNOT" or whatnot_connected
    result["actionRequiredReason"] = (
        result["blockers"][0] if result["blockers"] else None
    )
    return result
