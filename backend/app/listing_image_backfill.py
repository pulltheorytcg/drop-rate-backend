"""Fix live listings whose main picture is under Google's 500x500 minimum.

Owner decision, 2 Dec 2026: fix every small stock picture (25 live Dragon Ball
Super listings at the time: BT13 251x350, BT18 313x437, BT20/23/24 ~470x656 and
six pre-release cards at 260x364). Google enforces the minimum from 31 Jan 2027.

15 Dec 2026: a live raw-card product with NO picture whose card now has a stock
picture (e.g. a TCGplayer Pokemon picture or a football checklist picture,
both used only from our stored copy) is reported WOULD_ADD; apply makes the
stock picture (``stock_listing_image.ensure_stock_image``), attaches it as the
main picture and checks it by read-back. Pictures from our stored copy are
always uploaded as bytes, never by the source address.

Dry run first. For each live Shopify product the dry run reads (never writes)
the product's media and the card's stock picture, and reports what it would do.
``apply`` then, per exact printing:

1. takes the *same* exact-printing stock picture (the catalogue row's own source
   URL) and enlarges it to 500px on the short side, at most 2x
   (``listing_image_size``); a picture that would need more is left alone;
2. uploads it to Shopify Files and waits until Shopify reports it READY at
   500px or more;
3. in one database transaction, retires the old stock-picture row (kept, marked
   REJECTED/REVOKED with the reason, never deleted: §2 audit history) and
   records the new one with truthful provenance (source URL unchanged, original
   and new size, content hash);
4. for each live product showing that printing: adds the new picture, makes it
   the main picture, removes only the old stock picture from that product,
   then reads the product back and checks the main picture is the new one at
   500px or more;
5. re-runs the #1162 Google channel rule for that product, so a fixed product
   is offered to Google again.

eBay is never called. The report says, per product, whether a live eBay
listing exists for it: such a listing was built from the old stock picture's
Shopify link and probably still shows the small picture (eBay keeps its own
copy). Refreshing those is a separate, owner-approved step (see the runbook).

Never touched: price, stock, title, description, Online Store publication,
graded slabs (PSA/ACE products keep their own photos), first-party photos, and
products with more than one picture. Re-running is safe: a product whose main
picture is already 500px+ is skipped, and a printing whose new picture already
exists is reused, so a run that stopped half way simply carries on. That
includes an upload that reached Shopify Files but was never recorded (Shopify
slow to finish, or the database save failed): the file name carries the source
picture's hash and size, and a READY file with that name is reused instead of
uploading a second copy.

Founder routes (``shopify_one_off_jobs``) call ``run_backfill`` with optional
extras the command-line script leaves unset: ``product_ids`` (only these
products, filtered in the database), ``after`` and ``limit`` (report paging:
at most ``limit`` products after ``after``; the report's ``next_after`` is the
next page's ``after``; the script leaves ``limit`` unset and gets every
product, read from the database in keyset pages of ``ROW_PAGE`` rows), ``deadline`` (no new product check,
upload or swap is started past it; one already started is finished and
checked, never left half way) and ``audit`` (called per product after an
apply attempt, inside its own short transaction).
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict
from typing import Any, Awaitable, Callable, Collection
from uuid import UUID

from . import listing_image_size as sizing
from .language import clean_language
from . import stock_listing_image as stock
from .stock_listing_image import EXISTING_SQL, POLL_ATTEMPTS, POLL_SECONDS

log = logging.getLogger(__name__)

HELD_MARKER = ":temporary-sale-reference"
SAMPLE_LIMIT = 25
MAX_PRODUCTS = 1000  # most products one founder report page may cover
ROW_PAGE = 1000  # rows per database read; reads repeat until every live row is seen

LIVE_SQL = """select l.shopify_product_gid as product_id, l.id as link_id, l.owner_id, i.id as inventory_id, i.catalogue_id,
  i.language, i.grading_company, i.grade, p.product_type, p.game, p.name, p.set_name, p.card_number,
  p.variant, p.language as catalogue_language
 from tcg.shopify_inventory_links l
 join tcg.inventory_items i on i.id=l.inventory_id and i.owner_id=l.owner_id
 join tcg.catalogue_products p on p.id=i.catalogue_id
 where l.sync_state='PUBLISHED' and not l.test_mode and l.sold_at is null
   and nullif(btrim(l.shopify_product_gid),'') is not null
   and ($1::text is null or l.shopify_product_gid collate "C" > $1::text)
   and ($2::text[] is null or l.shopify_product_gid = any($2::text[]))
   and ($3::text is null or (l.shopify_product_gid collate "C", i.id) > ($3::text, $4::uuid))
 order by l.shopify_product_gid collate "C", i.id
 limit $5"""
# $1 report paging (strictly after this product), $2 only these products,
# $3/$4 keyset cursor (last row of the previous page), $5 rows per page.
# "C" collation keeps the database order identical to Python's string order.

# Read-only: live eBay listings for the copies on this product. eBay itself is
# never called; its listing pictures were taken from the stock picture's
# Shopify link when the listing was published.
EBAY_LIVE_SQL = """select inventory_id, listing_id, published_at from tcg.ebay_inventory_links
 where owner_id=$1 and inventory_id=any($2::uuid[]) and state='LIVE'
   and nullif(btrim(listing_id),'') is not null
 order by listing_id"""

# A first-party photo or slab photo is never replaced.
OWN_PHOTO_SQL = """select exists(select 1 from tcg.media_assets
 where shopify_file_gid=$1 and (scope='INVENTORY_ITEM' or rights_tier='FIRST_PARTY_CAPTURE'))"""

RETIRE_SQL = """update tcg.media_assets set approval_status='REJECTED',source_status='REVOKED',
   revoked_at=clock_timestamp(),revoked_by_user_id=$3,revocation_reason=$4,
   version=version+1,updated_at=clock_timestamp()
 where id=$1 and owner_id=$2 and version=$5 and scope='CANONICAL_CARD' and side='FRONT'
   and source_status='ACTIVE' and revoked_at is null
 returning id"""

REPLACE_SQL = """insert into tcg.media_assets(
   owner_id,catalogue_id,scope,side,source_type,rights_tier,source_provider,provider_asset_id,
   source_reference,public_source_url,permission_evidence_url,media_language,media_variant,
   rights_status,rights_basis,approval_status,approved_by_user_id,approved_at,alt_text,content_sha256,
   created_by_user_id,rights_verified_at,source_status,source_status_note,source_checked_at,
   shopify_file_status,shopify_file_gid,shopify_cdn_url)
 select owner_id,catalogue_id,'CANONICAL_CARD','FRONT',source_type,rights_tier,source_provider,provider_asset_id,
   source_reference,public_source_url,permission_evidence_url,media_language,media_variant,
   'VERIFIED',rights_basis,'APPROVED',$3,clock_timestamp(),alt_text,$4,
   $3,clock_timestamp(),'ACTIVE',left(coalesce(source_status_note,'') || ' · ' || $5,1000),clock_timestamp(),
   'READY',$6,$7
 from tcg.media_assets where id=$1 and owner_id=$2
 returning *"""


def _text(value: object) -> str:
    return " ".join(str(value or "").strip().split())


def _graded(row: dict) -> bool:
    return bool(_text(row.get("grading_company")) or _text(row.get("grade")))


def _outcome(product_id: str, code: str, reason: str, **extra) -> dict[str, Any]:
    return {"product_id": product_id, "status": code, "reason": reason, **extra}


async def _stock_picture(connection, row: dict) -> dict | None:
    language = clean_language(row.get("language")) or clean_language(row.get("catalogue_language"))
    catalogue_language = clean_language(row.get("catalogue_language"))
    if not language or (catalogue_language and catalogue_language != language):
        return None
    rows = [dict(r) for r in await connection.fetch(
        EXISTING_SQL, row["catalogue_id"], language, _text(row.get("variant")), row["owner_id"])]
    # Exact printing and language only (§9): EXISTING_SQL already requires them.
    return next((a for a in rows if a["approval_status"] == "APPROVED" and a["rights_status"] == "VERIFIED"
                 and a["owner_id"] == row["owner_id"]), None)


async def _ebay_status(connection, members: list[dict]) -> dict[str, Any]:
    rows = await connection.fetch(EBAY_LIVE_SQL, members[0]["owner_id"], [m["inventory_id"] for m in members])
    listings = [_text(r["listing_id"]) for r in rows]
    if not listings:
        return {"live_listings": [], "old_picture": "NO_LIVE_EBAY_LISTING"}
    return {"live_listings": listings, "old_picture": "PROBABLY",
            "note": "Live eBay listing built from the old small picture; this script does not update eBay."}


async def _file_size(shopify, file_id: str) -> tuple[str, tuple[int, int] | None]:
    row = await shopify.get_file(file_id)
    image = row.get("image") if isinstance(row.get("image"), dict) else {}
    width, height = image.get("width"), image.get("height")
    state = _text(row.get("fileStatus")).upper()
    known = all(isinstance(v, int) and not isinstance(v, bool) for v in (width, height))
    return state, ((width, height) if known else None)


def _ready_gid(asset: dict | None) -> str | None:
    if (asset and asset.get("approval_status") == "APPROVED" and asset.get("rights_status") == "VERIFIED"
            and asset.get("shopify_file_status") == "READY" and _text(asset.get("shopify_file_gid"))):
        return _text(asset["shopify_file_gid"])
    return None


async def _plan_add(connection, product_id: str, members: list[dict]) -> dict[str, Any]:
    """A live raw-card product with no picture at all, whose card now has a stock picture.

    15 Dec 2026: cards listed before their exact-printing picture existed (e.g. the TCGplayer
    Pokemon pictures and football checklist pictures, used from our stored copy only). WOULD_ADD
    when the stock picture is READY, or when Sell would make it now (``stock_picture_outlook``);
    apply then makes it through ``ensure_stock_image`` and attaches it. Reads only here.
    """
    member = members[0]
    label = " · ".join(_text(member.get(k)) for k in ("name", "card_number", "set_name") if member.get(k))
    common = {"card": label, "old_media_id": None, "ebay": await _ebay_status(connection, members)}
    asset = await _stock_picture(connection, member)
    gid = _ready_gid(asset)
    if gid:
        return _outcome(product_id, "WOULD_ADD", "The product has no picture; its stock picture is ready.",
                        asset_id=str(asset["id"]), new_media_id=gid, **common)
    if asset is None and await stock.stock_picture_outlook(
            connection, inventory_id=member["inventory_id"], owner_id=member["owner_id"]) == stock.READY:
        return _outcome(product_id, "WOULD_ADD", "The product has no picture; its stock picture can be made now.",
                        make_picture=True, **common)
    return _outcome(product_id, "SKIPPED_NO_PICTURE", "The product has no picture.")


async def _add_picture(connect, shopify, outcome: dict, members: list[dict], user_id: UUID) -> tuple[int, int]:
    """Make (if needed) and attach the stock picture to a product that had none; checked by read-back."""
    new_id = outcome.get("new_media_id")
    member = members[0]
    if not new_id:
        async with connect() as connection:
            answer = await stock.ensure_stock_image(connection, inventory_id=member["inventory_id"],
                                                    owner_id=member["owner_id"], user_id=user_id, client=shopify)
            asset = await _stock_picture(connection, member)
        new_id = _ready_gid(asset)
        if answer.get("state") != stock.READY or not new_id:
            raise ValueError(f"Stock picture not ready ({answer.get('state')}): {answer.get('reason') or ''}")
        outcome.update(asset_id=str(asset["id"]), new_media_id=new_id)
    return await _swap_product(shopify, outcome["product_id"], None, new_id, require_big=False)


async def plan_product(connection, shopify, product_id: str, members: list[dict], *,
                       include_held: bool = False, fetch=None) -> dict[str, Any]:
    """What would happen to one product. Reads only; never writes anywhere."""
    fetch = fetch or sizing.fetch_source
    if any(_graded(m) for m in members):
        return _outcome(product_id, "SKIPPED_GRADED", "Graded slab: it keeps its own photos.")
    if any(m.get("product_type") != "CARD" for m in members):
        return _outcome(product_id, "SKIPPED_NOT_A_CARD", "Not a single card.")
    if len({(m["catalogue_id"], m["owner_id"], clean_language(m.get("language"))) for m in members}) != 1:
        return _outcome(product_id, "SKIPPED_MIXED", "Copies on this product are not one printing and owner.")
    member = members[0]
    media = await shopify.product_media_images(product_id)
    if not media:
        return await _plan_add(connection, product_id, members)
    main = media[0]
    if sizing.big_enough(main["width"], main["height"]):
        return _outcome(product_id, "ALREADY_OK", "Main picture is already 500px or more.",
                        size=[main["width"], main["height"]])
    label = " · ".join(_text(member.get(k)) for k in ("name", "card_number", "set_name") if member.get(k))
    common = {"card": label, "size": [main["width"], main["height"]], "old_media_id": main["id"],
              "ebay": await _ebay_status(connection, members)}
    if len(media) != 1:
        return _outcome(product_id, "SKIPPED_SEVERAL_PICTURES",
                        "The product has more than one picture; left for a person.", **common)
    if await connection.fetchval(OWN_PHOTO_SQL, main["id"]):
        return _outcome(product_id, "SKIPPED_OWN_PHOTO", "The main picture is a real photo, not a stock picture.",
                        **common)
    asset = await _stock_picture(connection, member)
    if asset is None:
        return _outcome(product_id, "NO_STOCK_PICTURE",
                        "No approved stock picture for this exact printing and language.", **common)
    common["asset_id"] = str(asset["id"])
    if sizing.PENDING_MARKER in _text(asset.get("source_status_note")):
        common["sell_time_fallback"] = True  # Sell listed the original; noted on the row why
    if HELD_MARKER in _text(asset.get("provider_asset_id")) and not include_held:
        return _outcome(product_id, "HELD_FOR_CHECK",
                        "Temporary picture (pre-release card): a person must confirm it shows this exact "
                        "printing before it is enlarged. Re-run with --include-held after checking.", **common)
    # A previous run may already have made the new picture (partial failure): reuse it.
    gid = _text(asset.get("shopify_file_gid"))
    if asset.get("shopify_file_status") == "READY" and gid and gid != main["id"]:
        state, size = await _file_size(shopify, gid)
        if state == "READY" and size and sizing.big_enough(*size):
            return _outcome(product_id, "WOULD_SWAP", "A 500px+ picture for this printing already exists.",
                            new_size=list(size), new_media_id=gid, **common)
    if stock.copy_kind(asset["public_source_url"]):
        # TCGplayer / football checklist pictures: only from our stored copy, never downloaded.
        try:
            plan, small = stock.listing_picture_from_copy(await stock.our_copy(
                connection, asset["public_source_url"], timeout_seconds=sizing.SOURCE_SECONDS))
        except stock.OurCopyUnavailable as exc:
            return _outcome(product_id, "SOURCE_UNAVAILABLE", f"Our stored copy is not available ({exc}).",
                            **common)
        if plan is None or small:
            code = small or "UNREADABLE"
            return _outcome(product_id, code, "Our stored copy cannot be brought to 500px.", **common)
    else:
        data = await fetch(asset["public_source_url"])
        if not data:
            return _outcome(product_id, "SOURCE_UNAVAILABLE",
                            "The stock picture's source could not be downloaded just now.", **common)
        plan = sizing.plan_listing_picture(data)
        if isinstance(plan, sizing.Refusal):
            return _outcome(product_id, plan.code, plan.reason, **common)
    return _outcome(product_id, "WOULD_FIX", "Same picture, enlarged." if plan.enlarged else
                    "Same picture at its full source size.",
                    source_size=[plan.source_width, plan.source_height], new_size=[plan.width, plan.height],
                    picture=plan, **common)


async def _wait_ready(shopify, row: dict) -> tuple[str, tuple[int, int] | None]:
    file_id = _text(row.get("id"))
    if not file_id:
        raise ValueError("Shopify did not return a file id")
    for attempt in range(POLL_ATTEMPTS * 3 + 1):
        state, size = await _file_size(shopify, file_id)
        if state in {"READY", "FAILED"}:
            return state, size
        if attempt < POLL_ATTEMPTS * 3:
            await asyncio.sleep(POLL_SECONDS)
    return state, size


async def _new_picture(connect, shopify, asset: dict, plan: sizing.Picture, user_id: UUID) -> dict:
    """Upload the prepared picture, check it, then swap the stock-picture rows atomically."""
    alt = _text(asset.get("alt_text")) or "Card front"
    if plan.enlarged or stock.copy_kind(asset["public_source_url"]):
        # A picture made from our stored copy is always uploaded as bytes, never by source address.
        row = await sizing.upload_picture(shopify, plan, filename=alt, alt_text=alt)
    else:
        row = await shopify.create_file_from_url(source_url=asset["public_source_url"], alt_text=alt)
    state, size = await _wait_ready(shopify, row)
    if state != "READY" or not size or not sizing.big_enough(*size):
        raise ValueError(f"Shopify file is {state} at {size}; not used")
    file_row = await shopify.get_file(row["id"])
    image = file_row.get("image") if isinstance(file_row.get("image"), dict) else {}
    cdn = _text(image.get("url"))
    async with connect() as connection:
        retired = await connection.fetchval(
            RETIRE_SQL, asset["id"], asset["owner_id"], user_id,
            f"Replaced by the same picture at {size[0]}x{size[1]} (Google 500px minimum, owner decision "
            f"2 Dec 2026). Kept for history.", asset["version"])
        if retired is None:
            raise ValueError("The stock picture changed while this ran; re-run to pick up the new state")
        new = await connection.fetchrow(
            REPLACE_SQL, asset["id"], asset["owner_id"], user_id, plan.sha256,
            sizing.provenance_note(plan), row["id"], cdn if cdn.startswith("https://") else None)
        if new is None:
            raise ValueError("The replacement stock picture could not be recorded")
    return dict(new)


async def _swap_product(shopify, product_id: str, old_id: str | None, new_id: str, *,
                        require_big: bool = True) -> tuple[int, int]:
    """Make ``new_id`` the main picture; ``old_id`` None adds it to a product that had none."""
    await shopify.attach_file_to_product(file_id=new_id, product_id=product_id)
    await shopify.move_product_media_first(product_id=product_id, media_id=new_id)
    if old_id is not None and old_id != new_id:
        await shopify.detach_file_from_product(file_id=old_id, product_id=product_id)
    for attempt in range(POLL_ATTEMPTS * 3 + 1):
        media = await shopify.product_media_images(product_id)
        ids = [m["id"] for m in media]
        if (ids and ids[0] == new_id and (old_id is None or old_id == new_id or old_id not in ids)
                and (not require_big or sizing.big_enough(media[0]["width"], media[0]["height"]))):
            return media[0]["width"], media[0]["height"]
        if attempt < POLL_ATTEMPTS * 3:
            await asyncio.sleep(POLL_SECONDS)
    raise ValueError("Shopify readback does not show the new main picture yet; re-run to finish")


async def _live_products(connection, *, after: str | None, product_ids: Collection[str] | None,
                         max_products: int | None, page_rows: int = ROW_PAGE
                         ) -> tuple[dict[str, list[dict]], bool]:
    """Live rows grouped by product, read page by page (keyset) so no product is ever cut off.

    Returns the products (in order) and whether more products exist after the
    last one returned (only possible when ``max_products`` is set).
    """
    ids = sorted(set(product_ids)) if product_ids is not None else None
    products: dict[str, list[dict]] = defaultdict(list)
    cursor: tuple[str | None, Any] = (None, None)
    while True:
        rows = await connection.fetch(LIVE_SQL, after, ids, cursor[0], cursor[1], page_rows)
        for raw in rows:
            row = dict(raw)
            if (max_products is not None and row["product_id"] not in products
                    and len(products) >= max_products):
                return products, True
            products[row["product_id"]].append(row)
        if len(rows) < page_rows:
            return products, False
        cursor = (rows[-1]["product_id"], rows[-1]["inventory_id"])


TIME_BUDGET = "TIME_BUDGET"
Audit = Callable[[Any, dict, list[dict]], Awaitable[Any]]


async def _audit(connect, audit: Audit | None, outcome: dict, members: list[dict]) -> None:
    """Record one apply attempt. An audit failure is reported on the outcome, never hidden."""
    if audit is None:
        return
    try:
        async with connect() as connection:
            await audit(connection, outcome, members)
        outcome["audit_recorded"] = True
    except Exception as exc:  # noqa: BLE001 - the Shopify change already happened; say so
        log.error("LISTING_IMAGE_AUDIT_FAILED product=%s type=%s", outcome["product_id"], type(exc).__name__)
        outcome["audit_recorded"] = False


async def run_backfill(connect, shopify, *, settings, user_id: UUID | None = None, apply: bool = False,
                       include_held: bool = False, limit: int | None = None, fetch=None,
                       google_sync=None, product_ids: Collection[str] | None = None,
                       after: str | None = None, deadline: float | None = None,
                       clock: Callable[[], float] = time.monotonic,
                       audit: Audit | None = None) -> dict[str, Any]:
    """Dry run unless ``apply``. Returns a plain report; one product's failure never stops the rest.

    ``connect()`` returns an async context manager yielding a database
    connection inside its own short transaction (``user_connection``), so each
    printing's row swap commits on its own and never waits on Shopify calls.
    """
    if apply and user_id is None:
        raise ValueError("apply needs the acting user's id")
    if limit is not None and limit < 1:
        raise ValueError("limit out of range")
    if google_sync is None:
        from .shopify_google_channel import sync_google_channel as google_sync
    async with connect() as connection:
        products, more = await _live_products(connection, after=after, product_ids=product_ids,
                                              max_products=limit)
    if product_ids is not None:
        missing = set(product_ids) - set(products)
        if missing:
            raise ValueError("Not live Drop Rate listings: " + ", ".join(sorted(missing)))

    def out_of_time() -> bool:
        return deadline is not None and clock() >= deadline

    outcomes = []
    not_checked: list[str] = []
    for product_id, members in sorted(products.items()):
        if not_checked or out_of_time():
            not_checked.append(product_id)
            continue
        try:
            async with connect() as connection:
                outcomes.append(await plan_product(connection, shopify, product_id, members,
                                                   include_held=include_held, fetch=fetch))
        except Exception as exc:  # noqa: BLE001 - report per product, carry on
            log.warning("LISTING_IMAGE_PLAN_FAILED product=%s type=%s", product_id, type(exc).__name__)
            outcomes.append(_outcome(product_id, "FAILED", f"Could not check this product ({type(exc).__name__})."))

    if apply:
        for outcome in [o for o in outcomes if o["status"] == "WOULD_ADD"]:
            if out_of_time():
                outcome.update(status="NOT_REACHED", reason=TIME_BUDGET)
                continue
            outcome["applied"] = True
            members = products[outcome["product_id"]]
            try:
                size = await _add_picture(connect, shopify, outcome, members, user_id)
                google = await google_sync(shopify, settings=settings, product_id=outcome["product_id"])
                outcome.update(status="FIXED", added=True, new_size=list(size), google_channel=google.get("status"),
                               reason="Stock picture added to a listing that had none, and checked.")
            except Exception as exc:  # noqa: BLE001
                log.warning("LISTING_IMAGE_ADD_FAILED product=%s type=%s", outcome["product_id"], type(exc).__name__)
                outcome.update(status="FAILED", added=True, reason=f"Picture not added: {exc}"[:300])
            await _audit(connect, audit, outcome, members)
        by_asset: dict[str, list[dict]] = defaultdict(list)
        for outcome in outcomes:
            if outcome["status"] in {"WOULD_FIX", "WOULD_SWAP"}:
                by_asset[outcome["asset_id"]].append(outcome)
        for asset_id, group in by_asset.items():
            if out_of_time():
                for outcome in group:
                    outcome.update(status="NOT_REACHED", reason=TIME_BUDGET)
                continue
            new_id = group[0].get("new_media_id")
            if group[0]["status"] == "WOULD_FIX":
                try:
                    member = products[group[0]["product_id"]][0]
                    async with connect() as connection:
                        asset = await _stock_picture(connection, member)
                    if asset is None or str(asset["id"]) != asset_id:
                        raise ValueError("The stock picture changed while this ran")
                    new_id = (await _new_picture(connect, shopify, asset, group[0]["picture"], user_id))[
                        "shopify_file_gid"]
                except Exception as exc:  # noqa: BLE001
                    log.warning("LISTING_IMAGE_UPLOAD_FAILED asset=%s type=%s", asset_id, type(exc).__name__)
                    for outcome in group:
                        outcome.update(status="FAILED", reason=f"New picture not made: {exc}"[:300],
                                       applied=True)
                        await _audit(connect, audit, outcome, products[outcome["product_id"]])
                    continue
            for outcome in group:
                if out_of_time():
                    # Rows already swapped; a later run reuses the new picture (WOULD_SWAP).
                    outcome.update(status="NOT_REACHED", reason=TIME_BUDGET, new_media_id=new_id)
                    continue
                outcome["applied"] = True
                try:
                    size = await _swap_product(shopify, outcome["product_id"], outcome["old_media_id"], new_id)
                    google = await google_sync(shopify, settings=settings, product_id=outcome["product_id"])
                    outcome.update(status="FIXED", reason="Main picture replaced and checked.",
                                   new_size=list(size), new_media_id=new_id, google_channel=google.get("status"))
                except Exception as exc:  # noqa: BLE001
                    log.warning("LISTING_IMAGE_SWAP_FAILED product=%s type=%s", outcome["product_id"],
                                type(exc).__name__)
                    outcome.update(status="FAILED", reason=f"Picture swap not finished: {exc}"[:300])
                await _audit(connect, audit, outcome, products[outcome["product_id"]])

    counts: dict[str, int] = defaultdict(int)
    for outcome in outcomes:
        outcome.pop("picture", None)
        counts[outcome["status"]] += 1
    interesting = [o for o in outcomes if o["status"] not in {"ALREADY_OK", "SKIPPED_NO_PICTURE"}]
    ebay = [{"product_id": o["product_id"], "status": o["status"], "ebay_listing_ids": o["ebay"]["live_listings"]}
            for o in outcomes if (o.get("ebay") or {}).get("live_listings")]
    if not_checked:
        next_after = outcomes[-1]["product_id"] if outcomes else after
    else:
        next_after = outcomes[-1]["product_id"] if more and outcomes else None
    return {"mode": "APPLY" if apply else "DRY_RUN", "products_checked": len(outcomes),
            "products_not_checked": len(not_checked),
            # Pass as ``after`` to carry on; None once every live product has been looked at.
            "next_after": next_after, "resume_after": next_after, "more_products": bool(not_checked) or more,
            "time_budget_reached": bool(not_checked) or any(o.get("reason") == TIME_BUDGET for o in outcomes),
            "product_ids_to_fix": [o["product_id"] for o in outcomes
                                   if o["status"] in {"WOULD_FIX", "WOULD_SWAP", "WOULD_ADD"}],
            "product_ids_held": [o["product_id"] for o in outcomes if o["status"] == "HELD_FOR_CHECK"],
            "counts": dict(sorted(counts.items())), "sample": interesting[:SAMPLE_LIMIT],
            "ebay_listings_probably_showing_old_picture": ebay,
            "results": outcomes if product_ids is not None else None,
            "needs_attention": [o for o in outcomes if o["status"] not in
                                {"ALREADY_OK", "WOULD_FIX", "WOULD_SWAP", "WOULD_ADD", "FIXED", "SKIPPED_GRADED",
                                 "SKIPPED_NO_PICTURE", "SKIPPED_NOT_A_CARD"}]}
