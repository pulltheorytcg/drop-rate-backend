"""The official grader image of a slab, kept as the item's slab photo (owner slab test, 5 Dec 2026).

When a slab is added and its grader's own record (ACE public page, PSA API) gives a front image of
that certificate, the image is saved on the item with its source: an INVENTORY_ITEM / GRADED_SLAB
media row from OFFICIAL_PROVIDER, rights tier INTERNAL_REFERENCE_ONLY. That is the tier the owner
collection already shows for an official certificate image (inventory_reference_media.py): it is
never a Shopify or eBay listing image, and the storefront still needs the seller's own photo.

Only the graders whose official source offers a certificate image are used (PSA, ACE). For BGS, CGC
and TAG nothing documented offers one, so nothing changes for them. Best effort: a failure here never
fails the add.
"""
from __future__ import annotations

import logging
import re
from typing import Any
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

ACE_IMAGE_PREFIX = "https://collectible-images.ams3.cdn.digitaloceanspaces.com/public/collectible/"
SUPPORTED = ("PSA", "ACE")

INSERT_SQL = """
insert into tcg.media_assets(
  owner_id, inventory_id, scope, media_kind, side, capture_context,
  source_type, source_provider, source_reference, provider_asset_id, public_source_url,
  rights_tier, rights_status, rights_basis, rights_verified_at,
  approval_status, approved_by_user_id, approved_at, alt_text, media_language,
  created_by_user_id, source_status, source_checked_at
)
select $1, $2, 'INVENTORY_ITEM', 'IMAGE', 'FRONT', 'GRADED_SLAB',
       'OFFICIAL_PROVIDER', $3, $4, $5, $6,
       'INTERNAL_REFERENCE_ONLY', 'VERIFIED', $7, now(),
       'APPROVED', $8, now(), $9, $10,
       $8, 'ACTIVE', now()
where not exists (
  select 1 from tcg.media_assets m
  where m.inventory_id = $2 and m.scope = 'INVENTORY_ITEM' and m.side = 'FRONT'
    and m.source_type = 'OFFICIAL_PROVIDER' and m.provider_asset_id = $5 and m.revoked_at is null
)
returning id
"""


def official_front_image(record: Any) -> str | None:
    """The record's front image when it is the grader's own image of this certificate, else None."""
    provider = str(getattr(getattr(record, "provider", None), "value", getattr(record, "provider", "")) or "")
    certificate = str(getattr(record, "certificate_number", "") or "")
    url = str(getattr(record, "front_image_url", "") or "")
    if provider not in SUPPORTED or not getattr(record, "verified", False) or len(certificate) < 6:
        return None
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.port:
        return None
    if provider == "ACE":
        expected = f"{ACE_IMAGE_PREFIX}{certificate}/{certificate}_front.webp"
        return url if url == expected else None
    return url if parts.hostname.endswith(("psacard.com", "psacard.net", "collectors.com")) else None


def photo_row(record: Any, *, card_name: str, card_number: str, grade: str) -> dict[str, str] | None:
    """The values saved for the photo, with its source marked; None when there is no official image."""
    from .grading_certificates import certificate_agrees  # noqa: PLC0415
    url = official_front_image(record)
    # A mistyped certificate can name another card: its image is never saved on this one.
    if url is None or not certificate_agrees(record, card_number=card_number, card_name=card_name):
        return None
    provider = record.provider.value if hasattr(record.provider, "value") else str(record.provider)
    certificate = str(record.certificate_number)
    label = " · ".join(part for part in (card_name, card_number, f"{provider} {grade}".strip()) if part)
    return {
        "source_provider": provider,
        "source_reference": f"{provider} certificate {certificate} official record: {record.verification_url}",
        "provider_asset_id": f"{provider.lower()}-certificate:{certificate}:front",
        "public_source_url": url,
        "rights_basis": (f"Official {provider} certificate image of this slab ({certificate}), read from the "
                         f"grader's own record. Owner collection display only; not a storefront or "
                         f"marketplace licence."),
        "alt_text": re.sub(r"\s+", " ", f"{label} · official {provider} slab photo, certificate {certificate}")[:300],
        "media_language": str(getattr(record, "language_printing", "") or "") or None,
    }


async def save_official_slab_photo(connection: Any, *, owner_id: Any, inventory_id: Any, user_id: Any,
                                   record: Any, card_name: str, card_number: str, grade: str) -> dict[str, Any]:
    """Save the official front image as the slab's photo. Never raises; returns what happened."""
    row = photo_row(record, card_name=card_name, card_number=card_number, grade=grade)
    if row is None:
        return {"saved": False, "reason": "NO_MATCHING_OFFICIAL_IMAGE"}
    try:
        async with connection.transaction():
            saved = await connection.fetchval(
                INSERT_SQL, owner_id, inventory_id, row["source_provider"], row["source_reference"],
                row["provider_asset_id"], row["public_source_url"], row["rights_basis"], user_id,
                row["alt_text"], row["media_language"])
    except Exception as exc:  # noqa: BLE001 - the add stands without the photo
        log.warning("SLAB_OFFICIAL_PHOTO_FAILED type=%s", type(exc).__name__)
        return {"saved": False, "reason": "SAVE_FAILED"}
    return {"saved": bool(saved), "reason": None if saved else "ALREADY_SAVED", "source": row["source_provider"],
            "source_url": row["public_source_url"]}
