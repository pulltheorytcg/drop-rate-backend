"""A slab's grader photo: its listing picture (owner decisions, 5 Dec 2026).

When a slab is added and its grader's own verified record (ACE public page, PSA API) matches the
chosen card's number and name, the grader's photo of that exact slab is saved on the item with its
source (OFFICIAL_PROVIDER, GRADED_SLAB, INVENTORY_ITEM) as a STOREFRONT_ALLOWED listing picture: it
is the slab's first picture on Shopify and eBay (and on Whatnot through Shopify's Whatnot channel),
with the stock card picture second (media_resolver.resolve_storefront_media).

The picture is then copied once to our own object store (Supabase Storage, sha256 key) and the
Shopify file is made from that copy, so a listing never depends on the grader's CDN URL.

Only PSA and ACE publish such photos; BGS, CGC and TAG keep the seller-photo rule. The seller's scan
photo is never used: only the grader's own image URL for that certificate is accepted, here and in
the database function (migration 20261205210000). Best effort: a failure never fails the add.
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

import httpx

log = logging.getLogger(__name__)

ACE_IMAGE_PREFIX = "https://collectible-images.ams3.cdn.digitaloceanspaces.com/public/collectible/"
PSA_IMAGE_HOSTS = ("d1htnxwo4o0jhw.cloudfront.net",)
SUPPORTED = ("PSA", "ACE")
SIDES = ("FRONT", "BACK")
RIGHTS_BASIS = ("The grader's own photograph of this exact slab ({provider} certificate {certificate}), from "
                "the grader's public certificate record, used as the listing picture to sell this slab "
                "(owner decision 5 Dec 2026).")
SAVE_SQL = "select tcg.save_slab_grader_photo($1,$2,$3,$4,$5,$6,$7,$8,$9)"
COPY_SQL = "select tcg.record_slab_grader_photo_copy($1,$2,$3,$4)"
FILE_SQL = "select tcg.record_slab_grader_photo_file($1,$2,$3,$4,$5)"
ROW_SQL = "select * from tcg.slab_grader_photo_source($1)"
DOWNLOAD_TIMEOUT_S = 10.0
MAX_IMAGE_BYTES = 8_000_000


def _provider(record: Any) -> str:
    value = getattr(record, "provider", "")
    return str(getattr(value, "value", value) or "").upper()


def grader_image_url(record: Any, side: str) -> str | None:
    """The record's image for one side when it is the grader's own image of this certificate, else None."""
    provider, certificate = _provider(record), str(getattr(record, "certificate_number", "") or "")
    url = str(getattr(record, "front_image_url" if side == "FRONT" else "back_image_url", "") or "")
    if provider not in SUPPORTED or not getattr(record, "verified", False) or len(certificate) < 6:
        return None
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.port:
        return None
    if provider == "ACE":
        expected = f"{ACE_IMAGE_PREFIX}{certificate}/{certificate}_{side.lower()}.webp"
        return url if url == expected else None
    host = parts.hostname.lower()
    return url if host in PSA_IMAGE_HOSTS or host == "psacard.com" or host.endswith(".psacard.com") else None


def official_front_image(record: Any) -> str | None:
    return grader_image_url(record, "FRONT")


def photo_rows(record: Any, *, card_name: str, card_number: str, grade: str) -> list[dict[str, str | None]]:
    """The listing photos to save (front first), with their source; empty when the record is not this card."""
    from .grading_certificates import certificate_agrees  # noqa: PLC0415
    # A mistyped certificate can name another card: its photo is never saved on this one.
    if not certificate_agrees(record, card_number=card_number, card_name=card_name):
        return []
    provider, certificate = _provider(record), str(record.certificate_number)
    label = " · ".join(part for part in (card_name, card_number, f"{provider} {grade}".strip()) if part)
    rows = []
    for side in SIDES:
        url = grader_image_url(record, side)
        if url is None:
            continue
        rows.append({
            "side": side, "provider": provider, "certificate": certificate, "url": url,
            "source_reference": f"{provider} certificate {certificate} official record: {record.verification_url}",
            "alt_text": re.sub(r"\s+", " ", f"{label} · {provider} slab photo, {side.lower()}, "
                                            f"certificate {certificate}")[:300],
            "media_language": str(getattr(record, "language_printing", "") or "") or None,
            "rights_basis": RIGHTS_BASIS.format(provider=provider, certificate=certificate),
        })
    return rows if rows and rows[0]["side"] == "FRONT" else []


def photo_row(record: Any, *, card_name: str, card_number: str, grade: str) -> dict[str, str | None] | None:
    rows = photo_rows(record, card_name=card_name, card_number=card_number, grade=grade)
    return rows[0] if rows else None


def error_text(exc: BaseException) -> str:
    """The database's own message (e.g. 'slab grader photo: not allowed for this account'), never DETAIL."""
    message = " ".join(str(getattr(exc, "message", None) or exc).split())
    return f"{type(exc).__name__}: {message[:200]}"


async def save_grader_photos(connection: Any, *, inventory_id: Any, record: Any, card_name: str,
                             card_number: str, grade: str, errors: list[str] | None = None) -> list[str]:
    """Save (or promote) the grader photos as the slab's listing pictures. Never raises; the ids saved.

    A failure's message is logged and, when ``errors`` is given, added to it for the founder's screen."""
    saved: list[str] = []
    for row in photo_rows(record, card_name=card_name, card_number=card_number, grade=grade):
        try:
            async with connection.transaction():
                media_id = await connection.fetchval(
                    SAVE_SQL, inventory_id, row["provider"], row["certificate"], row["side"], row["url"],
                    row["source_reference"], row["alt_text"], row["media_language"], row["rights_basis"])
        except Exception as exc:  # noqa: BLE001 - the add stands without the photo
            text = error_text(exc)
            log.warning("SLAB_GRADER_PHOTO_SAVE_FAILED side=%s error=%s", row["side"], text)
            if errors is not None:
                errors.append(f"{row['side']}: {text}")
            continue
        if media_id:
            saved.append(str(media_id))
    return saved


async def save_official_slab_photo(connection: Any, *, owner_id: Any, inventory_id: Any, user_id: Any,
                                   record: Any, card_name: str, card_number: str, grade: str) -> dict[str, Any]:
    """At add: save the grader photos; the copy and the Shopify file follow in the background."""
    del owner_id, user_id  # the database function binds the item's owner and the signed-in user
    if getattr(record, "source", None) == "PSA_DEVELOPER_API":
        # 12 Dec 2026 (Fable, from PSA's terms): a PSA picture on Shopify/eBay must be refreshed or removed within
        # 60 days of the look-up. Until that refresh job exists, PSA developer pictures are shown (our own
        # route, <= 60-day cache) but never saved as listing pictures.
        return {"saved": False, "reason": "PSA_LISTING_PICTURES_NOT_YET", "media_ids": []}
    rows = photo_rows(record, card_name=card_name, card_number=card_number, grade=grade)
    if not rows:
        return {"saved": False, "reason": "NO_MATCHING_OFFICIAL_IMAGE", "media_ids": []}
    media_ids = await save_grader_photos(connection, inventory_id=inventory_id, record=record,
                                         card_name=card_name, card_number=card_number, grade=grade)
    if not media_ids:
        return {"saved": False, "reason": "SAVE_FAILED", "media_ids": []}
    return {"saved": True, "reason": None, "source": rows[0]["provider"], "source_url": rows[0]["url"],
            "media_ids": media_ids}


async def _download(url: str) -> bytes | None:
    async with httpx.AsyncClient(timeout=httpx.Timeout(DOWNLOAD_TIMEOUT_S), follow_redirects=False) as client:
        response = await client.get(url, headers={"Accept": "image/webp,image/png,image/jpeg"})
    if response.status_code != 200 or not response.content or len(response.content) > MAX_IMAGE_BYTES:
        return None
    if response.headers.get("content-type", "").split(";", 1)[0].lower() not in {
            "image/webp", "image/png", "image/jpeg"}:
        return None
    return response.content


async def prepare_listing_photo(pool: Any, *, media_id: Any, actor_user_id: Any, request_id: str,
                                client: Any = None, store: Any = None) -> dict[str, Any]:
    """Copy one grader photo to our store and make its Shopify file from that copy. Never raises."""
    from .db import user_connection  # noqa: PLC0415
    from .object_storage import configured_object_storage  # noqa: PLC0415
    from .r2_media import ReferenceImagePayload, optimized_media_bytes  # noqa: PLC0415
    from .stock_listing_image import _poll  # noqa: PLC0415
    try:
        async with user_connection(pool, UUID(str(actor_user_id)), f"slab-grader-photo:{request_id}") as connection:
            row = await connection.fetchrow(ROW_SQL, media_id)
        if row is None:
            return {"state": "NOT_FOUND"}
        row = dict(row)
        if row["shopify_file_status"] == "READY" and row["shopify_file_gid"] and row["content_sha256"]:
            return {"state": "READY"}
        store = store or configured_object_storage()
        if store is None:
            log.warning("SLAB_GRADER_PHOTO_NO_OBJECT_STORE media_id=%s", media_id)
            return {"state": "NO_OBJECT_STORE"}
        data = await _download(str(row["public_source_url"]))
        if data is None:
            return {"state": "SOURCE_UNAVAILABLE"}
        content_type = "image/webp" if data[8:12] == b"WEBP" else ("image/png" if data[:4] == b"\x89PNG" else "image/jpeg")
        webp = await asyncio.to_thread(optimized_media_bytes, ReferenceImagePayload(content_type=content_type, data=data))
        receipt = await asyncio.to_thread(store.put_verified_media, webp)
        if receipt.get("verified") is not True:
            return {"state": "COPY_NOT_VERIFIED"}
        async with user_connection(pool, UUID(str(actor_user_id)), f"slab-grader-photo:{request_id}") as connection:
            await connection.fetchval(COPY_SQL, media_id, receipt["key"], receipt["sha256"], receipt["size_bytes"])
        if row["shopify_file_status"] == "READY" and row["shopify_file_gid"]:
            return {"state": "READY", "copied": True}
        if client is None:
            from .shopify_pipeline import _client  # noqa: PLC0415
            client = _client()
        signed = await asyncio.to_thread(store.signed_media_url, receipt["key"])
        file_row = await client.create_file_from_url(source_url=signed, alt_text=str(row["alt_text"] or "Slab photo"))
        file_row, file_id, state = await _poll(client, file_row)
        image = file_row.get("image") if isinstance(file_row.get("image"), dict) else {}
        cdn = str(image.get("url") or "")
        async with user_connection(pool, UUID(str(actor_user_id)), f"slab-grader-photo:{request_id}") as connection:
            await connection.fetchval(FILE_SQL, media_id, state, file_id, cdn if cdn.startswith("https://") else None,
                                      None if state != "FAILED" else "Shopify could not process the grader photo")
        return {"state": state, "copied": True}
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - the listing falls back to the seller-photo rule
        log.warning("SLAB_GRADER_PHOTO_PREPARE_FAILED media_id=%s type=%s", media_id, type(exc).__name__)
        return {"state": "FAILED"}


async def prepare_listing_photos(pool: Any, *, media_ids: list[str], actor_user_id: Any, request_id: str) -> None:
    """Background task after an add: each grader photo, one at a time."""
    for media_id in media_ids:
        await prepare_listing_photo(pool, media_id=media_id, actor_user_id=actor_user_id, request_id=request_id)
