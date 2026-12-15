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
* graded slabs get the stock picture too (owner decision 5 Dec 2026): it is
  their second listing picture, after the grader's own photo of the slab; a
  slab without a ready grader photo still needs the seller's photos, and the
  stock picture alone never lists a slab (media_resolver);
* a picture under Google's 500x500 minimum is enlarged (same picture, at most
  2x, see ``listing_image_size``) before it goes to Shopify, so new listings
  can be offered to Google (owner decision 2 Dec 2026); if it cannot be, for
  any reason, the original is used exactly as before, the reason is noted on
  the row (``ENLARGE_PENDING_V1``) for the backfill, and the #1162 rule keeps
  that product off Google. A listing never ends up without a picture because
  of the enlargement;
* the Sell request holds a database connection while this runs, so a picture
  already known to be 500px+ is never downloaded and the whole enlargement
  attempt has a tight time budget (``SELL_BUDGET_SECONDS``);
* provenance is recorded truthfully on the row;
* two sources are used only from Drop Rate's own stored copy, never by
  address (owner confirmed both on 14 Dec 2026): TCGplayer product pictures
  that the TCGCSV pass filled into TCGdex Pokemon references
  (``tcgcsv_pokemon_artwork.tcgplayer_image_url``, the exact path only), and the
  one football checklist picture of exactly the linked card
  (``football_checklist_api.exact_linked_picture``). Their Shopify file is made
  from the bytes of our VERIFIED copy in ``tcg.reference_image_mirrors``
  (staged upload); until that copy exists the card waits (PREPARING) and the
  source is never handed to Shopify (``COPY_ONLY``).

It never raises: a listing that cannot get a picture stays approved and
queued, with a plain reason.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import logging
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from . import listing_image_size as sizing
from .language import clean_language
from .shopify_client import ShopifyFileNotFound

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
# A picture Shopify reported FAILED is made again from its approved source,
# but not more than once an hour from the same stored state (a source that is
# down for a while, such as an HTTP 503 during ingestion, gets another chance;
# a permanently broken one cannot make a new Shopify file on every call).
FAILED_RETRY_AFTER = timedelta(hours=1)
ERROR_CHARS = 300
# Sell-time bounds for enlarging a small picture. The Sell request holds a
# pooled database connection (and an open transaction with the uncommitted
# stock-picture row the publish needs), so it cannot be released here; instead
# the whole attempt (size check, download, staged upload) stops after
# SELL_BUDGET_SECONDS and the original is used. Only the final fileCreate call
# runs outside the budget so a file Shopify created is never lost track of.
SELL_PROBE_SECONDS = 2.0
SELL_SOURCE_SECONDS = 3.0
SELL_TRANSFER_SECONDS = 4.0
SELL_BUDGET_SECONDS = 6.0

ITEM_SQL = """select i.id,i.catalogue_id,i.language,i.grading_company,i.grade,
 p.product_type,p.game,p.name,p.set_name,p.card_number,p.variant,p.language as catalogue_language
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
   shopify_cdn_url=coalesce($5,shopify_cdn_url),shopify_error=$6,version=version+1,updated_at=clock_timestamp()
 where id=$1 and owner_id=$2 returning *"""


# Only used when the picture was enlarged: the stored bytes are no longer the
# source's own, so record their hash and what was done (provenance, §10).
ENLARGED_SQL = """update tcg.media_assets set content_sha256=$3,version=version+1,updated_at=clock_timestamp(),
   source_status_note=left(coalesce(source_status_note,'') || ' · ' || $4,1000)
 where id=$1 and owner_id=$2 returning *"""

# Sell had to list the original small picture: say why, so the backfill can
# report and fix it later ($4 clears a hash left by an enlarged copy that
# Shopify then failed to process).
PENDING_SQL = """update tcg.media_assets set version=version+1,updated_at=clock_timestamp(),
   content_sha256=case when $4 then null else content_sha256 end,
   source_status_note=left(coalesce(source_status_note,'') || ' · ' || $3,1000)
 where id=$1 and owner_id=$2 returning *"""


# The automatic listing sync runs as the maintenance actor, who is not a member
# of the seller's account, so the media_assets row rules refuse its writes.
# For that case two narrow database functions create the stock picture and
# record its Shopify file (migration 20261205100000); a seller's own request
# keeps the ordinary statements above.
MEMBER_SQL = """select exists(select 1 from tcg.owner_memberships
 where owner_id=$1 and user_id=tcg.current_user_id() and active)"""
CREATE_FN_SQL = "select tcg.create_stock_picture($1,$2,$3,$4,$5,$6)"
RECORD_FN_SQL = "select tcg.record_stock_picture_file($1,$2,$3,$4,$5,$6,$7,$8)"
SYNC_MARK = "created by the listing sync"

# Sources used only from our own stored copy (owner, 14 Dec 2026). The sync's
# function checks the same: exact path, exact library row, VERIFIED copy
# (migration 20261215120000_mirrored_stock_pictures.sql).
TCGPLAYER, FOOTBALL = "TCGPLAYER", "FOOTBALL"
COPY_SOURCES = {
    TCGPLAYER: ("TCGplayer product picture (TCGCSV catalogue), Drop Rate stored copy",
                "TCGplayer product picture filled from the TCGCSV catalogue export"),
    FOOTBALL: ("Sports Card Checklist front picture, Drop Rate stored copy",
               "Sports Card Checklist front picture of exactly this card"),
}
CREATE_COPY_FN_SQL = "select tcg.create_mirrored_stock_picture($1,$2,$3,$4,$5,$6)"
COPY_MARKER = "OUR_COPY_V1"
# Our VERIFIED copy of exactly this source address. Pokemon copies belong to a
# TCGdex library row with that picture; football copies to one checklist card.
COPY_SQL = """select m.provider,m.system_code,m.language,m.provider_id,m.object_key,m.content_sha256,m.size_bytes
 from tcg.reference_image_mirrors m
 where m.source_url=$1 and m.status='VERIFIED' and m.object_key is not null
   and m.content_sha256 is not null and m.size_bytes>0
   and ((m.provider,m.system_code)=('TCGdex','POKEMON_TCG') and exists(select 1 from tcg.reference_cards r
          where (r.provider,r.system_code,r.language,r.provider_id)=(m.provider,m.system_code,m.language,m.provider_id)
            and r.image_url=m.source_url)
     or (m.provider,m.system_code,m.language)=('sportscardchecklist','SPORTS_CARDS','English'))
 order by m.verified_at desc nulls last limit 1"""


class OurCopyUnavailable(RuntimeError):
    """A copy-only source has no readable stored copy: never fall back to its address."""


def copy_kind(url: object) -> str | None:
    """TCGPLAYER / FOOTBALL when this picture may only be used from our stored copy."""
    from .tcgcsv_pokemon_artwork import tcgplayer_image_url
    if tcgplayer_image_url(url):
        return TCGPLAYER
    from .football_checklist_api import is_picture_address
    return FOOTBALL if is_picture_address(url) else None


async def _copy_row(connection, url: str) -> dict | None:
    row = await connection.fetchrow(COPY_SQL, url)
    row = dict(row) if row else None
    if row and copy_kind(url) == FOOTBALL and row["provider"] != "sportscardchecklist":
        return None
    if row and copy_kind(url) == TCGPLAYER and row["provider"] != "TCGdex":
        return None
    return row


async def our_copy(connection, url: str, *, timeout_seconds: float = SELL_SOURCE_SECONDS) -> bytes:
    """The bytes of our VERIFIED stored copy of this source picture (checked byte for byte)."""
    from .object_storage import configured_object_storage
    row = await _copy_row(connection, url)
    if row is None:
        raise OurCopyUnavailable("NO_VERIFIED_COPY")
    store = configured_object_storage()
    if store is None:
        raise OurCopyUnavailable("STORAGE_NOT_CONFIGURED")
    try:
        async with asyncio.timeout(timeout_seconds):
            return await asyncio.to_thread(store.read_verified_media, row["object_key"],
                                           expected_sha256=row["content_sha256"],
                                           expected_size=int(row["size_bytes"]))
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - reported as unavailable, never replaced by the source
        raise OurCopyUnavailable(f"COPY_UNREADABLE_{type(exc).__name__}") from exc


def listing_picture_from_copy(data: bytes) -> tuple[sizing.Picture | None, str | None]:
    """(listing picture, reason it stays small) from our stored copy (a WebP).

    The copy is re-encoded once (JPEG, or PNG with transparency) because Shopify
    file names and Google expect those; then the ordinary 500px rule applies:
    enlarged up to 2x, or kept at its own size with TOO_SMALL_TO_ENLARGE (the
    #1162 rule keeps such a product off Google, as for any small picture).
    """
    image = sizing._open(data)  # noqa: SLF001 - same bounded decoder as the listing pictures
    if image is None:
        return None, "UNREADABLE"
    has_alpha = image.mode in {"RGBA", "LA"} or (image.mode == "P" and "transparency" in image.info)
    out = io.BytesIO()
    if has_alpha:
        image.convert("RGBA").save(out, format="PNG", optimize=True)
        mime = "image/png"
    else:
        image.convert("RGB").save(out, format="JPEG", quality=92, optimize=True)
        mime = "image/jpeg"
    converted = out.getvalue()
    plan = sizing.plan_listing_picture(converted)
    if isinstance(plan, sizing.Refusal):
        if plan.code != "TOO_SMALL_TO_ENLARGE":
            return None, plan.code
        width, height = image.width, image.height
        return sizing.Picture(converted, mime, width, height, width, height,
                              hashlib.sha256(converted).hexdigest()), plan.code
    return plan, None


def copy_note(picture: sizing.Picture, source_sha256: str | None = None) -> str:
    """Provenance for a listing picture made from our copy (kept under 500 characters)."""
    origin = f" (stored copy sha256 {source_sha256[:16]})" if source_sha256 else ""
    size = (sizing.provenance_note(picture) if picture.enlarged else
            f"Stock picture {picture.width}x{picture.height}, re-encoded as {picture.mime_type} without other change.")
    return (f"{COPY_MARKER}: made from Drop Rate's stored copy of the source picture{origin}; the source "
            f"address is never given to Shopify. " + size)[:480]


def _text(value: object) -> str:
    return " ".join(str(value or "").strip().split())


def _one_line(value: object) -> str:
    return _text(value)[:ERROR_CHARS]


def _failed_retry_due(asset: dict) -> bool:
    """A FAILED picture may be made again once its failure is older than FAILED_RETRY_AFTER."""
    changed = asset.get("updated_at")
    if not isinstance(changed, datetime):
        return True
    if changed.tzinfo is None:
        changed = changed.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - changed >= FAILED_RETRY_AFTER


def _file_error(row: dict) -> str:
    """Shopify's own reason for a FAILED file (``fileErrors``), kept short for the row."""
    errors = row.get("fileErrors")
    parts = []
    for error in errors if isinstance(errors, list) else []:
        if isinstance(error, dict):
            text = " ".join(p for p in (_text(error.get("code")), _text(error.get("message"))) if p)
            if text:
                parts.append(text)
    return _one_line("Shopify file processing failed" + (": " + "; ".join(parts) if parts else ""))


def _answer(state: str) -> dict[str, Any]:
    return {"state": state, "reason": REASONS.get(state)}


async def _reference_url(connection, item: dict) -> str | None:
    from .owner_inventory import add_reference_artwork  # imports quick_sell's dependencies; keep lazy

    probe = {"id": item["id"], "catalogue_id": item["catalogue_id"], "language": item.get("language"),
             "grading_company": None, "grade": None, "product_type": "CARD"}
    await add_reference_artwork(connection, [probe], football=False)
    url = probe.get("reference_image_url")
    return url if isinstance(url, str) and url.startswith("https://") else None


async def _football_url(connection, item: dict) -> str | None:
    """The football checklist picture of exactly this card (never a parallel's base card), or None."""
    if item.get("game") != "Sports Cards":
        return None
    from .football_checklist_api import exact_linked_picture
    picture = await exact_linked_picture(connection, item["catalogue_id"])
    return picture["source_url"] if picture else None


async def _stock_source(connection, item: dict) -> tuple[str | None, str | None]:
    """(picture address, copy kind) for this card; the catalogue reference first, then football."""
    url = await _reference_url(connection, item) or await _football_url(connection, item)
    return url, (copy_kind(url) if url else None)


async def _record(connection, asset: dict, *, delegated: bool, state: str | None = None,
                  file_id: str | None = None, cdn: str | None = None, error: str | None = None,
                  sha256: str | None = None, clear_sha256: bool = False, note: str | None = None,
                  sql: str = "file") -> dict | None:
    """Write the Shopify file result: the ordinary statements for a member, the function otherwise."""
    if delegated:
        await connection.fetchval(RECORD_FN_SQL, asset["id"], state or asset.get("shopify_file_status"),
                                  file_id or asset.get("shopify_file_gid"), cdn, error, sha256, clear_sha256, note)
        return dict(await connection.fetchrow("select * from tcg.media_assets where id=$1", asset["id"]) or {}) or None
    if sql == "file":
        return await connection.fetchrow(FILE_SQL, asset["id"], asset["owner_id"], state, file_id, cdn, error)
    if sql == "enlarged":
        return await connection.fetchrow(ENLARGED_SQL, asset["id"], asset["owner_id"], sha256, note)
    return await connection.fetchrow(PENDING_SQL, asset["id"], asset["owner_id"], note, clear_sha256)


async def _stage(connection, asset: dict, client, *, delegated: bool = False) -> dict:
    """Put the picture into Shopify Files and wait briefly for it to be ready.

    A copy-only source (``copy_kind``) is uploaded from the bytes of our stored
    copy; its address is never given to Shopify, not even as a fallback.
    """
    status, file_id = asset.get("shopify_file_status"), _text(asset.get("shopify_file_gid"))
    if status == "READY" and file_id:
        return asset
    if status == "FAILED" and not _failed_retry_due(asset):
        return asset
    kind = copy_kind(asset.get("public_source_url"))
    enlarged, pending, was_enlarged = None, None, sizing.NOTE_MARKER in _text(asset.get("source_status_note"))
    copy_sha = None

    async def create():
        nonlocal copy_sha
        if kind is None:
            return await _create_file(asset, client)
        copy = await our_copy(connection, asset["public_source_url"])
        copy_sha = hashlib.sha256(copy).hexdigest()
        return await _create_file_from_copy(asset, client, copy)

    if status in {"NOT_UPLOADED", "FAILED"} or not file_id:
        if status == "FAILED":
            log.warning("STOCK_IMAGE_FAILED_FILE_RETRY asset_id=%s file=%s error=%s", asset.get("id"), file_id,
                        _one_line(asset.get("shopify_error")))
        row, enlarged, pending = await create()
    else:
        try:
            row = await client.get_file(file_id)
        except ShopifyFileNotFound:
            # The stored file no longer exists in Shopify (it was deleted, or it
            # never finished and Shopify dropped it). Make it again from the
            # same approved source instead of asking about a missing file forever.
            log.warning("STOCK_IMAGE_FILE_MISSING asset_id=%s file=%s status=%s; creating it again",
                        asset.get("id"), file_id, status)
            row, enlarged, pending = await create()
    row, file_id, state = await _poll(client, row)
    if state == "FAILED" and kind is None and (enlarged is not None or was_enlarged):
        # Shopify could not process the enlarged copy: list the original instead,
        # exactly as before this change, rather than leave the listing without one.
        log.warning("STOCK_IMAGE_ENLARGED_FILE_FAILED asset_id=%s", asset.get("id"))
        row = await client.create_file_from_url(source_url=asset["public_source_url"],
                                                alt_text=_text(asset.get("alt_text")))
        row, file_id, state = await _poll(client, row)
        enlarged, pending, was_enlarged = None, "SHOPIFY_COULD_NOT_PROCESS_ENLARGED_COPY", True
    image = row.get("image")
    cdn = _text(image.get("url")) if isinstance(image, dict) else ""
    error = _file_error(row) if state == "FAILED" else None
    if state == "FAILED":
        log.warning("STOCK_IMAGE_SHOPIFY_FILE_FAILED asset_id=%s file=%s error=%s", asset.get("id"), file_id, error)
    cdn = cdn if cdn.startswith("https://") else None
    updated = await _record(connection, asset, delegated=delegated, state=state, file_id=file_id,
                            cdn=cdn, error=error)
    if enlarged is not None and updated is not None:
        note = copy_note(enlarged, copy_sha) if kind else sizing.provenance_note(enlarged)
        updated = await _record(connection, updated, delegated=delegated, state=state, file_id=file_id,
                                sha256=enlarged.sha256, note=note, sql="enlarged") or updated
    if pending and updated is not None:
        if kind:
            note = (f"{sizing.PENDING_MARKER}: {pending}; listed from our stored copy at its own size "
                    f"(it would need more than {sizing.MAX_ENLARGE:g}x to reach {sizing.MIN_PX}px).")
        else:
            note = (f"{sizing.PENDING_MARKER}: {pending}; listed with the original picture as published by its "
                    f"source. Run the small-picture backfill to enlarge it.")
        updated = await _record(connection, updated, delegated=delegated, state=state, file_id=file_id,
                                clear_sha256=was_enlarged and not kind, note=note, sql="pending") or updated
    return dict(updated) if updated else {**asset, "shopify_file_status": state, "shopify_file_gid": file_id}


async def _create_file_from_copy(asset: dict, client, copy: bytes) -> tuple[dict, sizing.Picture, str | None]:
    """Shopify file made from our stored copy (staged upload), reusing one an earlier attempt made.

    Returns (Shopify file row, the uploaded picture, reason it stays small or None).
    Any failure raises: there is no fallback to the source address.
    """
    picture, reason = listing_picture_from_copy(copy)
    if picture is None:
        raise OurCopyUnavailable(f"COPY_{reason}")
    alt = _text(asset.get("alt_text"))
    name = sizing.upload_filename(picture, alt or "card")
    reused = await sizing.find_uploaded(client, picture, name)
    if reused is not None:
        return reused, picture, reason
    resource_url = await sizing.stage_picture(client, picture, name, transfer_seconds=SELL_TRANSFER_SECONDS)
    return await client.create_file_from_url(source_url=resource_url, alt_text=alt), picture, reason


async def _poll(client, row: dict) -> tuple[dict, str, str]:
    """Wait briefly (POLL_ATTEMPTS x POLL_SECONDS) for Shopify to finish the file."""
    for attempt in range(POLL_ATTEMPTS + 1):
        file_id, state = _text(row.get("id")), _text(row.get("fileStatus")).upper()
        if not file_id or state not in {"UPLOADED", "PROCESSING", "READY", "FAILED"}:
            raise ValueError("unexpected Shopify file answer")
        if state in {"READY", "FAILED"} or attempt == POLL_ATTEMPTS:
            return row, file_id, state
        await asyncio.sleep(POLL_SECONDS)
        row = await client.get_file(file_id)
    raise AssertionError("unreachable")


async def _prepare_enlarged(url: str, alt: str, client):
    """(picture, reused file row, staged resource URL, reason the original is used).

    No download when the size is already known to be 500px+ (or known too
    small to enlarge). Nothing is created in Shopify Files here.
    """
    size = sizing.known_size(url) or await sizing.probe_size(url, timeout_seconds=SELL_PROBE_SECONDS)
    if size is not None and sizing.big_enough(*size):
        return None, None, None, None
    if size is not None and not sizing.enlargeable(*size):
        return None, None, None, "TOO_SMALL_TO_ENLARGE"
    data = await sizing.fetch_source(url, timeout_seconds=SELL_SOURCE_SECONDS)
    if not data:
        return None, None, None, "SOURCE_UNAVAILABLE"
    plan = sizing.plan_listing_picture(data)
    if isinstance(plan, sizing.Refusal):
        return None, None, None, plan.code
    if not plan.enlarged:
        return None, None, None, None
    name = sizing.upload_filename(plan, alt or "card")
    reused = await sizing.find_uploaded(client, plan, name)
    if reused is not None:
        return plan, reused, None, None
    resource_url = await sizing.stage_picture(client, plan, name, transfer_seconds=SELL_TRANSFER_SECONDS)
    return plan, None, resource_url, None


async def _create_file(asset: dict, client) -> tuple[dict, sizing.Picture | None, str | None]:
    """Create the Shopify file, enlarging a picture under 500px when allowed.

    Returns (Shopify file row, enlarged picture or None, reason the original
    was used or None). Any problem with the enlargement (timeout, download,
    upload, Shopify refusal) falls back to the original source URL as before:
    a sale never waits long on it and a listing never loses its picture.
    """
    url, alt = asset["public_source_url"], _text(asset.get("alt_text"))
    picture = row = resource_url = reason = None
    try:
        async with asyncio.timeout(SELL_BUDGET_SECONDS):
            picture, row, resource_url, reason = await _prepare_enlarged(url, alt, client)
    except asyncio.CancelledError:
        raise
    except TimeoutError:
        picture, row, reason = None, None, "TIMEOUT"
    except Exception as exc:  # noqa: BLE001 - enlarging is best effort; the original is used
        picture, row, reason = None, None, f"ERROR_{type(exc).__name__}"
    if picture is not None and row is None:
        try:
            row = await client.create_file_from_url(source_url=resource_url, alt_text=alt)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            picture, row, reason = None, None, f"UPLOAD_{type(exc).__name__}"
    if picture is not None:
        return row, picture, None
    if reason:
        log.warning("STOCK_IMAGE_KEPT_SMALL asset_id=%s code=%s", asset.get("id"), reason)
    return await client.create_file_from_url(source_url=url, alt_text=alt), None, reason


async def stock_picture_outlook(connection, *, inventory_id: UUID, owner_id: UUID) -> str:
    """Read only: what ``ensure_stock_image`` would find for this card if it were sold now.

    READY     a stock picture exists, or Sell can make it from the one trusted catalogue picture
    NONE      there is no trusted picture for this exact printing and language yet
    REJECTED  a person rejected the picture for this printing
    SKIPPED   not a card, not this owner's, or unknown

    It follows the same steps as ``ensure_stock_image`` up to the first write, creates nothing, approves
    nothing and never calls Shopify. For the Sell sheet's "Sell when ready" (14 Dec 2026). Never raises.
    """
    try:
        row = await connection.fetchrow(ITEM_SQL, inventory_id, owner_id)
        if row is None:
            return SKIPPED
        item = dict(row)
        if item["product_type"] != "CARD":
            return SKIPPED
        language = clean_language(item.get("language")) or clean_language(item.get("catalogue_language"))
        catalogue_language = clean_language(item.get("catalogue_language"))
        if not language or (catalogue_language and catalogue_language != language):
            return NONE
        existing = [dict(r) for r in await connection.fetch(EXISTING_SQL, item["catalogue_id"], language,
                                                            _text(item.get("variant")), owner_id)]
        if any(a["approval_status"] == "APPROVED" and a["rights_status"] == "VERIFIED"
               and a["shopify_file_status"] == "READY" and _text(a.get("shopify_file_gid")) for a in existing):
            return READY
        mine = next((a for a in existing if a["owner_id"] == owner_id), None)
        if mine is None:
            if any(a["approval_status"] == "REJECTED" for a in existing):
                return REJECTED
            url, kind = await _stock_source(connection, item)
            if not url:
                return NONE
            # A copy-only source is ready once our stored copy exists (never the source address).
            return READY if kind is None or await _copy_row(connection, url) else NONE
        if mine["approval_status"] == "REJECTED":
            return REJECTED
        if mine["approval_status"] == "PENDING" and mine["rights_status"] != "VERIFIED":
            return NONE
        return READY
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - the sheet then offers the ordinary Sell
        log.warning("STOCK_IMAGE_OUTLOOK_FAILED inventory_id=%s type=%s", inventory_id, type(exc).__name__)
        return SKIPPED


async def ensure_stock_image(connection, *, inventory_id: UUID, owner_id: UUID, user_id: UUID,
                             client=None) -> dict[str, Any]:
    """Make the stock picture for this card ready for its listing. Never raises."""
    try:
        row = await connection.fetchrow(ITEM_SQL, inventory_id, owner_id)
        if row is None:
            return _answer(SKIPPED)
        item = dict(row)
        if item["product_type"] != "CARD":
            return _answer(SKIPPED)
        language = clean_language(item.get("language")) or clean_language(item.get("catalogue_language"))
        catalogue_language = clean_language(item.get("catalogue_language"))
        if not language or (catalogue_language and catalogue_language != language):
            return _answer(NONE)
        variant = _text(item.get("variant"))
        # The automatic sync is not a member of the seller's account (see MEMBER_SQL).
        delegated = not await connection.fetchval(MEMBER_SQL, owner_id)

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
            url, kind = await _stock_source(connection, item)
            if not url:
                return _answer(NONE)
            if kind is not None and await _copy_row(connection, url) is None:
                # Copy-only source (TCGplayer / football checklist): wait for our stored
                # copy (reference mirror worker / the seller opening the card); never hotlink.
                log.warning("STOCK_IMAGE_WAITING_FOR_OUR_COPY inventory_id=%s source=%s", inventory_id, kind)
                return _answer(PREPARING)
            host = (urlsplit(url).hostname or "").lower()
            alt = " · ".join(part for part in (_text(item.get("name")), _text(item.get("set_name")),
                                              _text(item.get("card_number")), language) if part)[:500]
            if delegated and kind is not None:
                # The sync's narrow function for copy-only sources: it re-checks the exact
                # path, the library row / football link and our VERIFIED copy.
                created = await connection.fetchval(CREATE_COPY_FN_SQL, inventory_id, owner_id, url, language,
                                                    variant, alt)
                rows = await connection.fetch(EXISTING_SQL, item["catalogue_id"], language, variant, owner_id)
                mine = next((dict(r) for r in rows if (created and r["id"] == created)
                             or (not created and r["owner_id"] == owner_id)), None)
                if mine is None:
                    return _answer(PREPARING)
            elif delegated:
                if host not in OFFICIAL_HOSTS:
                    # Only official publisher pictures may be created on a seller's
                    # behalf; others are made when the seller lists it themselves.
                    log.warning("STOCK_IMAGE_NEEDS_SELLER inventory_id=%s reason=NOT_OFFICIAL_HOST", inventory_id)
                    return _answer(PREPARING)
                created = await connection.fetchval(CREATE_FN_SQL, inventory_id, owner_id, url, language,
                                                    variant, alt)
                rows = await connection.fetch(EXISTING_SQL, item["catalogue_id"], language, variant, owner_id)
                mine = next((dict(r) for r in rows if (created and r["id"] == created)
                             or (not created and r["owner_id"] == owner_id)), None)
                if mine is None:
                    return _answer(PREPARING)
        if mine is None and kind is not None:  # a seller's own request, copy-only source
            provider, described = COPY_SOURCES[kind]
            inserted = await connection.fetchrow(
                INSERT_SQL, owner_id, item["catalogue_id"], "LICENSED_PROVIDER", provider[:200],
                f"catalogue:{item['catalogue_id']}", f"{described} for {alt}"[:500], url, LEGAL_BASIS_URL,
                language, variant, RIGHTS_BASIS, user_id, alt or "Card front",
                (f"{described} ({host}); listed only from Drop Rate's stored copy, never by its address; "
                 f"approved automatically at Sell (owner rule 29 Nov 2026; source confirmed 14 Dec 2026)")[:1000])
        elif mine is None:  # a seller's own request (delegated requests returned or found theirs above)
            inserted = await connection.fetchrow(
                INSERT_SQL, owner_id, item["catalogue_id"],
                "OFFICIAL_PROVIDER" if host in OFFICIAL_HOSTS else "LICENSED_PROVIDER",
                f"Catalogue reference ({host})"[:200], f"catalogue:{item['catalogue_id']}",
                f"Catalogue reference picture for {alt}"[:500], url, LEGAL_BASIS_URL, language, variant,
                RIGHTS_BASIS, user_id, alt or "Card front",
                f"Catalogue reference picture from {host}; approved automatically at Sell (owner rule 29 Nov 2026)"[:1000])
        if mine is None:
            if inserted is None:  # another request created it first
                again = [dict(r) for r in await connection.fetch(EXISTING_SQL, item["catalogue_id"], language, variant, owner_id)]
                mine = next((a for a in again if a["owner_id"] == owner_id), None)
                if mine is None:
                    return _answer(PREPARING)
            else:
                mine = dict(inserted)
        if (delegated and SYNC_MARK not in _text(mine.get("source_status_note"))
                and not (mine["approval_status"] == "APPROVED" and mine["shopify_file_status"] == "READY")):
            # A row the seller's own request made: only the seller can finish it.
            # Never upload a Shopify file whose result could not be recorded.
            log.warning("STOCK_IMAGE_NEEDS_SELLER inventory_id=%s reason=SELLER_ROW", inventory_id)
            return _answer(PREPARING)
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
        try:
            staged = await _stage(connection, mine, client, delegated=delegated)
        except OurCopyUnavailable as exc:
            log.warning("STOCK_IMAGE_WAITING_FOR_OUR_COPY inventory_id=%s reason=%s", inventory_id, exc)
            return _answer(PREPARING)
        if staged.get("shopify_file_status") == "READY":
            return _answer(READY)
        return _answer(FAILED if staged.get("shopify_file_status") == "FAILED" else PREPARING)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - a picture problem must never fail the sale
        # The Sell / sync transaction usually rolls back after this, so the log
        # line is the durable record: say what Shopify (or the code) actually said.
        log.error("STOCK_IMAGE_PREPARE_FAILED inventory_id=%s type=%s detail=%s", inventory_id,
                  type(exc).__name__, _one_line(exc))
        return _answer(FAILED)
