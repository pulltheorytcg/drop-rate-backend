"""Stock picture for a card that is about to be listed (plan 18, finding F1).

Owner rule, 29 Nov 2026: "the images that get uploaded are always stock
images. never the scanned image", approved automatically, used "for the
purpose of selling". This overrides CLAUDE.md §2 ("auto-approve unverified
media") for stock pictures on listings, by the owner's decision.

Until now nothing created the stock picture for a newly scanned card, so the
publisher refused it ("exact storefront-allowed canonical front image") and no
screen let anyone fix that. This module makes the picture ready at Sell time:

* it only ever uses the catalogue's own reference picture for that exact
  printing and language (the one the seller already sees in the app) and only
  when there is exactly one trusted picture, so one printing's art is never
  shown for another (CLAUDE.md §9);
* the seller's scan photo is never touched or published;
* a picture a person rejected stays rejected;
* graded slabs are left alone: their own photos are the customer-facing
  evidence (CLAUDE.md §10) and the owner has not asked to change that;
* a picture under Google's 500x500 minimum is enlarged (same picture, at most
  2x, see ``listing_image_size``) before it goes to Shopify, so new listings
  can be offered to Google (owner decision 2 Dec 2026); if it cannot be, the
  original is used and the #1162 rule keeps that product off Google;
* provenance is recorded truthfully on the row.

It never raises: a listing that cannot get a picture stays approved and
queued, with a plain reason.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from . import listing_image_size as sizing
from .language import clean_language

log = logging.getLogger(__name__)

LEGAL_BASIS_URL = "https://www.legislation.gov.uk/ukpga/1988/48/section/63"
RIGHTS_BASIS = (
    "Stock catalogue picture used only to advertise the sale of this genuine physical card "
    "(UK CDPA 1988 s63). Approved automatically under the owner's rule of 29 Nov 2026; "
    "not approved for social, merchandise, AI training or unrelated marketing."
)
OFFICIAL_HOSTS = {"www.onepiece-cardgame.com", "en.onepiece-cardgame.com", "asia-en.onepiece-cardgame.com",
                  "www.pokemon.com", "assets.pokemon.com", "www.dbs-cardgame.com", "www.pokemon-card.com"}
READY, PREPARING, NONE, SKIPPED, REJECTED, FAILED = "READY", "PREPARING", "NONE", "SKIPPED", "REJECTED", "FAILED"
REASONS = {
    PREPARING: "The stock picture for this card is being prepared. It will be listed automatically.",
    NONE: "There is no stock picture for this exact printing yet, so it cannot be listed.",
    REJECTED: "The stock picture for this printing was rejected by Drop Rate.",
    FAILED: "The stock picture could not be prepared just now. It will be tried again.",
}
POLL_ATTEMPTS, POLL_SECONDS = 4, 1.5

ITEM_SQL = """select i.id,i.catalogue_id,i.language,i.grading_company,i.grade,
 p.product_type,p.name,p.set_name,p.card_number,p.variant,p.language as catalogue_language
 from tcg.inventory_items i join tcg.catalogue_products p on p.id=i.catalogue_id
 where i.id=$1 and i.owner_id=$2"""

# Any owner's live stock picture for this printing counts (the publisher reads
# them the same way); this owner's own row is preferred for updates.
EXISTING_SQL = """select * from tcg.media_assets
 where catalogue_id=$1 and scope='CANONICAL_CARD' and side='FRONT'
   and rights_tier='STOREFRONT_ALLOWED' and source_status='ACTIVE' and revoked_at is null
   and lower(btrim(coalesce(media_language,'')))=lower(btrim($2))
   and lower(btrim(coalesce(media_variant,'')))=lower(btrim($3))
 order by case when approval_status='APPROVED' and shopify_file_status='READY' then 0 else 1 end,
          case when owner_id=$4 then 0 else 1 end, created_at desc, id"""

INSERT_SQL = """insert into tcg.media_assets(
   owner_id,catalogue_id,scope,side,source_type,rights_tier,source_provider,provider_asset_id,
   source_reference,public_source_url,permission_evidence_url,media_language,media_variant,
   rights_status,rights_basis,approval_status,approved_by_user_id,approved_at,alt_text,
   created_by_user_id,rights_verified_at,source_status,source_status_note,source_checked_at)
 values($1,$2,'CANONICAL_CARD','FRONT',$3,'STOREFRONT_ALLOWED',$4,$5,$6,$7,$8,$9,$10,
   'VERIFIED',$11,'APPROVED',$12,clock_timestamp(),$13,$12,clock_timestamp(),'ACTIVE',$14,clock_timestamp())
 on conflict do nothing returning *"""

APPROVE_SQL = """update tcg.media_assets set approval_status='APPROVED',approved_by_user_id=$3,
   approved_at=clock_timestamp(),version=version+1,updated_at=clock_timestamp(),
   source_status_note=left(coalesce(source_status_note,'') || ' · Approved automatically at Sell (owner rule 29 Nov 2026)',1000)
 where id=$1 and owner_id=$2 and approval_status='PENDING' and rights_status='VERIFIED' returning *"""

FILE_SQL = """update tcg.media_assets set shopify_file_status=$3,shopify_file_gid=$4,
   shopify_cdn_url=coalesce($5,shopify_cdn_url),shopify_error=null,version=version+1,updated_at=clock_timestamp()
 where id=$1 and owner_id=$2 returning *"""


# Only used when the picture was enlarged: the stored bytes are no longer the
# source's own, so record their hash and what was done (provenance, §10).
ENLARGED_SQL = """update tcg.media_assets set content_sha256=$3,version=version+1,updated_at=clock_timestamp(),
   source_status_note=left(coalesce(source_status_note,'') || ' · ' || $4,1000)
 where id=$1 and owner_id=$2 returning *"""


def _text(value: object) -> str:
    return " ".join(str(value or "").strip().split())


def _answer(state: str) -> dict[str, Any]:
    return {"state": state, "reason": REASONS.get(state)}


async def _reference_url(connection, item: dict) -> str | None:
    from .owner_inventory import add_reference_artwork  # imports quick_sell's dependencies; keep lazy

    probe = {"id": item["id"], "catalogue_id": item["catalogue_id"], "language": item.get("language"),
             "grading_company": None, "grade": None, "product_type": "CARD"}
    await add_reference_artwork(connection, [probe])
    url = probe.get("reference_image_url")
    return url if isinstance(url, str) and url.startswith("https://") else None


async def _stage(connection, asset: dict, client) -> dict:
    """Put the picture into Shopify Files and wait briefly for it to be ready."""
    status, file_id = asset.get("shopify_file_status"), _text(asset.get("shopify_file_gid"))
    if status == "READY" and file_id:
        return asset
    if status == "FAILED":
        return asset
    enlarged = None
    if status == "NOT_UPLOADED" or not file_id:
        row, enlarged = await _create_file(asset, client)
    else:
        row = await client.get_file(file_id)
    for attempt in range(POLL_ATTEMPTS + 1):
        file_id, state = _text(row.get("id")), _text(row.get("fileStatus")).upper()
        if not file_id or state not in {"UPLOADED", "PROCESSING", "READY", "FAILED"}:
            raise ValueError("unexpected Shopify file answer")
        if state in {"READY", "FAILED"} or attempt == POLL_ATTEMPTS:
            break
        await asyncio.sleep(POLL_SECONDS)
        row = await client.get_file(file_id)
    image = row.get("image")
    cdn = _text(image.get("url")) if isinstance(image, dict) else ""
    updated = await connection.fetchrow(FILE_SQL, asset["id"], asset["owner_id"], state, file_id,
                                        cdn if cdn.startswith("https://") else None)
    if enlarged is not None and updated is not None:
        updated = await connection.fetchrow(ENLARGED_SQL, asset["id"], asset["owner_id"], enlarged.sha256,
                                            sizing.provenance_note(enlarged)) or updated
    return dict(updated) if updated else {**asset, "shopify_file_status": state, "shopify_file_gid": file_id}


async def _create_file(asset: dict, client) -> tuple[dict, sizing.Picture | None]:
    """Create the Shopify file, enlarging a picture under 500px when allowed.

    Falls back to the source URL as before when the picture cannot be read,
    is already big enough, or is too small to enlarge: a sale never waits on it.
    """
    url, alt = asset["public_source_url"], _text(asset.get("alt_text"))
    try:
        data = await sizing.fetch_source(url)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - measuring is best effort; upload from the URL as before
        data = None
    plan =sizing.plan_listing_picture(data) if data else None
    if isinstance(plan, sizing.Picture) and plan.enlarged:
        row = await sizing.upload_picture(client, plan, filename=alt or "card", alt_text=alt)
        return row, plan
    if isinstance(plan, sizing.Refusal):
        log.warning("STOCK_IMAGE_KEPT_SMALL asset_id=%s code=%s", asset.get("id"), plan.code)
    return await client.create_file_from_url(source_url=url, alt_text=alt), None


async def ensure_stock_image(connection, *, inventory_id: UUID, owner_id: UUID, user_id: UUID,
                             client=None) -> dict[str, Any]:
    """Make the stock picture for this card ready for its listing. Never raises."""
    try:
        row = await connection.fetchrow(ITEM_SQL, inventory_id, owner_id)
        if row is None:
            return _answer(SKIPPED)
        item = dict(row)
        if item["product_type"] != "CARD" or _text(item.get("grading_company")) or _text(item.get("grade")):
            return _answer(SKIPPED)
        language = clean_language(item.get("language")) or clean_language(item.get("catalogue_language"))
        catalogue_language = clean_language(item.get("catalogue_language"))
        if not language or (catalogue_language and catalogue_language != language):
            return _answer(NONE)
        variant = _text(item.get("variant"))

        existing = [dict(r) for r in await connection.fetch(EXISTING_SQL, item["catalogue_id"], language, variant, owner_id)]
        ready = next((a for a in existing if a["approval_status"] == "APPROVED" and a["rights_status"] == "VERIFIED"
                      and a["shopify_file_status"] == "READY" and _text(a.get("shopify_file_gid"))), None)
        if ready:
            return _answer(READY)
        mine = next((a for a in existing if a["owner_id"] == owner_id), None)
        if mine is None and any(a["approval_status"] == "REJECTED" for a in existing):
            return _answer(REJECTED)
        if mine is not None and mine["approval_status"] == "REJECTED":
            return _answer(REJECTED)

        if mine is None:
            url = await _reference_url(connection, item)
            if not url:
                return _answer(NONE)
            host = (urlsplit(url).hostname or "").lower()
            alt = " · ".join(part for part in (_text(item.get("name")), _text(item.get("set_name")),
                                              _text(item.get("card_number")), language) if part)[:500]
            inserted = await connection.fetchrow(
                INSERT_SQL, owner_id, item["catalogue_id"],
                "OFFICIAL_PROVIDER" if host in OFFICIAL_HOSTS else "LICENSED_PROVIDER",
                f"Catalogue reference ({host})"[:200], f"catalogue:{item['catalogue_id']}",
                f"Catalogue reference picture for {alt}"[:500], url, LEGAL_BASIS_URL, language, variant,
                RIGHTS_BASIS, user_id, alt or "Card front",
                f"Catalogue reference picture from {host}; approved automatically at Sell (owner rule 29 Nov 2026)"[:1000])
            if inserted is None:  # another request created it first
                again = [dict(r) for r in await connection.fetch(EXISTING_SQL, item["catalogue_id"], language, variant, owner_id)]
                mine = next((a for a in again if a["owner_id"] == owner_id), None)
                if mine is None:
                    return _answer(PREPARING)
            else:
                mine = dict(inserted)
        if mine["approval_status"] == "PENDING":
            if mine["rights_status"] != "VERIFIED":
                return _answer(NONE)
            approved = await connection.fetchrow(APPROVE_SQL, mine["id"], owner_id, user_id)
            if approved is not None:
                mine = dict(approved)
        if mine["approval_status"] != "APPROVED":
            return _answer(PREPARING)

        if client is None:
            from .shopify_pipeline import _client
            client = _client()
        staged = await _stage(connection, mine, client)
        if staged.get("shopify_file_status") == "READY":
            return _answer(READY)
        return _answer(FAILED if staged.get("shopify_file_status") == "FAILED" else PREPARING)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - a picture problem must never fail the sale
        log.error("STOCK_IMAGE_PREPARE_FAILED inventory_id=%s type=%s", inventory_id, type(exc).__name__)
        return _answer(FAILED)
