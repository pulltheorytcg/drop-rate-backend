"""Founders: what a comic or manga row really shows, cover and price, read only (19 Dec 2026).

The library coverage report counts a picture only when it is approved media, a library printing's
picture or a profile reference image. Book covers come by two other paths, both decided at request
time and neither kept in ``tcg.media_assets``, so every book read as "no picture" there:

* PUBLISHER: a reviewed publisher cover for the exact edition (``book_artwork.book_cover_reference``),
  served through our own thumbnail route. If the rule accepts it, the cover is shown.
* OPEN_LIBRARY: a community cover looked up by the exact imported edition id
  (``book_community_artwork.community_cover_reference``). The browser loads it straight from Open
  Library. The rule can only say the reference is OFFERED; whether Open Library holds a picture for
  that edition is not known to us, and an edition without one shows the placeholder.

This report runs those same two rules, and the asking-price look-up's own readiness rule
(``book_ebay_context.edition_target``), over every book row, split into the rows sellers can see and
the rows hidden as out of scope on 4 Dec 2026 (``HIDDEN_OUT_OF_SCOPE``). Hidden rows are measured as
they would read if the hide were reversed, and are never mixed into the visible figures.

Source check (off unless TCG_BOOK_COVER_SOURCE_CHECK_ENABLED is true): ``?check_source=true`` asks
Open Library's documented Books API (https://openlibrary.org/dev/docs/api/books), 50 edition ids a
request, whether each offered edition of a VISIBLE book has a cover (hidden rows are never asked about), so "offered" becomes "has a picture at the
source". It reads edition facts only: no cover image is requested, kept or mirrored
(https://openlibrary.org/dev/docs/api/covers forbids crawling the Covers API). A reply that cannot be
read counts the edition as UNKNOWN, never as pictured and never as bare. Answers are kept in this
process for a day. Nothing is written anywhere.

Founder only: GET /api/v1/founder/book-coverage/report
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from datetime import date, datetime, timezone
from typing import Annotated, Any
from uuid import uuid4

import httpx
from fastapi import APIRouter, Depends, Query, Request

from .access_control import require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .book_artwork import book_cover_reference
from .book_community_artwork import community_cover_reference
from .book_ebay_context import edition_target
from .db import user_connection

log = logging.getLogger(__name__)

SOURCE_CHECK_FLAG = "TCG_BOOK_COVER_SOURCE_CHECK_ENABLED"
BOOKS_API = "https://openlibrary.org/api/books"
BOOKS_API_TERMS = "https://openlibrary.org/dev/docs/api/books"
BATCH = 50
MAX_BATCHES = 40                 # 2,000 editions: every book row today with room to spare
PAUSE_SECONDS = 1.0
CACHE_SECONDS = 24 * 3600
USER_AGENT = "DropRateCatalogue/1.0 (edition cover presence check)"
EDITION_ID = re.compile(r"OL[1-9][0-9]*M")
COVER_URL = re.compile(r"https://covers\.openlibrary\.org/b/id/[1-9][0-9]*-[SML]\.jpg")
HIDDEN = "HIDDEN_OUT_OF_SCOPE"

ROWS_SQL = """select b.*,p.product_type,p.language,p.identity_key,
    to_jsonb(p)-array['id','identity_key','created_at'] as catalogue_product,
    pr.identity_status as profile_status,pr.release_date as profile_release_date,
    h.previous_identity_status,
    m.provider_id as mapping_provider_id,m.source_reference as mapping_source_reference,
    m.match_status as mapping_status,m.verification_basis as mapping_verification_basis,
    m.metadata as mapping_metadata,
    exists(select 1 from tcg.inventory_items i where i.catalogue_id=p.id
           and i.status not in ('SOLD','WITHDRAWN')) as in_stock,
    a.status as asking_status,a.item_count as asking_item_count,a.expires_at as asking_expires_at
  from tcg.catalogue_products p
  join tcg.comic_printing_details b on b.catalogue_id=p.id
  join tcg.catalogue_product_profiles pr on pr.catalogue_id=p.id
    and pr.system_code=b.system_code and pr.collectible_type='COMIC'
  left join tcg.catalogue_scope_hides h on h.catalogue_id=p.id and h.restored_at is null
  left join tcg.provider_catalogue_mappings m on m.catalogue_id=p.id
    and m.system_code=b.system_code and m.source_provider='OPEN_LIBRARY'
    and m.provider_entity_type='COMIC_PRINTING'
    and m.provider_variant_key='' and m.provider_language=''
  left join tcg.book_asking_prices a on a.catalogue_id=p.id
  where p.product_type='COMIC'
  order by p.id"""

_cache: dict[str, tuple[float, bool]] = {}


def source_check_enabled() -> bool:
    return os.getenv(SOURCE_CHECK_FLAG, "false").strip().lower() in {"1", "true", "yes"}


def classify(rows: list[dict[str, Any]], *, now: datetime) -> list[dict[str, Any]]:
    """One entry per book: which cover rule accepts it, whether it can be priced, what price it shows."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(str(row["catalogue_id"]), []).append(dict(row))
    out = []
    for catalogue_id, variants in grouped.items():
        first = variants[0]
        hidden = first.get("profile_status") == HIDDEN
        views = []
        for row in variants:
            released = row.get("profile_release_date")
            if isinstance(released, str):
                try:
                    released = date.fromisoformat(released)
                except ValueError:
                    released = None
            # A hidden book is read as the book it was before the hide, as exact barcode look-up does.
            views.append({**row, "profile_release_date": released,
                          "profile_status": row.get("previous_identity_status") if hidden
                          else row.get("profile_status")})
        view = views[0]
        try:
            publisher = book_cover_reference(view, view.get("language"))
        except (ValueError, TypeError, KeyError):
            publisher = None
        community = None
        if not publisher:
            found = [c for c in (community_cover_reference(v) for v in views if v.get("mapping_provider_id")) if c]
            # Two provider mappings must not pick an arbitrary picture (as community_book_covers).
            if len(found) == 1 and found[0]["language"] == view.get("language"):
                community = found[0]
        try:
            target = edition_target(view)
        except (ValueError, TypeError, KeyError):
            target = None
        expires = first.get("asking_expires_at")
        live = (first.get("asking_status") == "AVAILABLE" and expires is not None and expires > now)
        out.append({"catalogue_id": catalogue_id, "system_code": first.get("system_code"), "hidden": hidden,
                    "in_stock": bool(first.get("in_stock")),
                    "cover": "PUBLISHER" if publisher else "OPEN_LIBRARY" if community else "NONE",
                    "edition_id": community["edition_id"] if community else None,
                    "has_isbn": bool(first.get("barcode_gtin")), "price_lookup_ready": target is not None,
                    "asking": "PRICED" if live else "NOT_FOUND" if first.get("asking_status") == "NO_EXACT_LISTINGS"
                    and expires is not None and expires > now else "LAPSED" if first.get("asking_status") else "NEVER_TRIED",
                    "asking_listings": int(first.get("asking_item_count") or 0) if live else 0,
                    "title": first.get("series_title"), "number": first.get("issue_number")})
    return out


def summarise(books: list[dict[str, Any]], pictured: dict[str, bool] | None = None) -> dict[str, Any]:
    """Counts per scope (visible / hidden) and line. ``pictured`` is the source check's answer by
    edition id; without it the Open Library count is "offered" and nothing more is claimed."""
    def block(part: list[dict[str, Any]]) -> dict[str, Any]:
        total = len(part)
        offered = [b for b in part if b["cover"] == "OPEN_LIBRARY"]
        result = {"total": total, "in_stock": sum(b["in_stock"] for b in part),
                  "cover_publisher": sum(b["cover"] == "PUBLISHER" for b in part),
                  "cover_open_library_offered": len(offered),
                  "cover_none": sum(b["cover"] == "NONE" for b in part),
                  "has_isbn": sum(b["has_isbn"] for b in part),
                  "price_lookup_ready": sum(b["price_lookup_ready"] for b in part),
                  "price_shown": sum(b["asking"] == "PRICED" for b in part),
                  "price_shown_3_listings": sum(b["asking_listings"] >= 3 for b in part),
                  "price_not_found": sum(b["asking"] == "NOT_FOUND" for b in part),
                  "price_never_tried_or_lapsed": sum(b["asking"] in {"NEVER_TRIED", "LAPSED"} for b in part)}
        if pictured is not None:
            yes = sum(pictured.get(b["edition_id"]) is True for b in offered)
            no = sum(pictured.get(b["edition_id"]) is False for b in offered)
            result.update(cover_open_library_pictured=yes, cover_open_library_bare=no,
                          cover_open_library_unknown=len(offered) - yes - no,
                          cover_shown=result["cover_publisher"] + yes)
        return result
    out = {}
    for scope, hidden in (("visible", False), ("hidden_out_of_scope", True)):
        part = [b for b in books if b["hidden"] is hidden]
        out[scope] = {"all": block(part), "by_line": {
            line: block([b for b in part if b["system_code"] == line])
            for line in sorted({str(b["system_code"]) for b in part})}}
    return out


def read_batch(asked: list[str], payload: Any) -> dict[str, bool]:
    """Open Library's reply for one batch: edition id -> has a cover. Unreadable entries are left out."""
    if not isinstance(payload, dict):
        raise ValueError("BOOKS_API_REPLY_NOT_AN_OBJECT")
    out = {}
    for edition_id in asked:
        entry = payload.get("OLID:" + edition_id)
        # An edition the source does not return (merged, withdrawn) is unknown, not bare.
        if not isinstance(entry, dict) or entry.get("bib_key") != "OLID:" + edition_id:
            continue
        thumbnail = entry.get("thumbnail_url")
        if thumbnail is None:
            out[edition_id] = False
        elif isinstance(thumbnail, str) and COVER_URL.fullmatch(thumbnail):
            out[edition_id] = True
    return out


async def check_source(edition_ids: list[str], *, client: Any = None, pause: float = PAUSE_SECONDS,
                       monotonic: Any = time.monotonic) -> dict[str, Any]:
    """Ask Open Library which of these editions has a cover. Stops at the first failed request; what
    was answered before it is kept, the rest stays unknown."""
    wanted = sorted({e for e in edition_ids if isinstance(e, str) and EDITION_ID.fullmatch(e)})
    now = monotonic()
    known = {e: _cache[e][1] for e in wanted if e in _cache and _cache[e][0] > now}
    todo = [e for e in wanted if e not in known][:BATCH * MAX_BATCHES]
    report = {"asked": len(wanted), "from_memory": len(known), "requests": 0, "stopped": None}
    own = client is None
    client = client or httpx.AsyncClient(timeout=20, follow_redirects=False,
                                         headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    try:
        for start in range(0, len(todo), BATCH):
            batch = todo[start:start + BATCH]
            if report["requests"] and pause:
                await asyncio.sleep(pause)
            try:
                report["requests"] += 1
                response = await client.get(BOOKS_API, params={
                    "bibkeys": ",".join("OLID:" + e for e in batch), "format": "json"})
                if response.status_code != 200:
                    report["stopped"] = f"HTTP_{response.status_code}"
                    break
                answers = read_batch(batch, response.json())
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                report["stopped"] = type(exc).__name__
                break
            for edition_id, has_cover in answers.items():
                _cache[edition_id] = (monotonic() + CACHE_SECONDS, has_cover)
                known[edition_id] = has_cover
    finally:
        if own:
            await client.aclose()
    return {**report, "answered": len(known), "pictured": known}


router = APIRouter(prefix="/api/v1/founder/book-coverage", tags=["catalogue"],
                   dependencies=[Depends(require_platform_admin_request)])


@router.get("/report")
async def book_coverage_report(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)],
                               check_source: Annotated[bool, Query()] = False) -> dict:
    """Read only: covers and prices the app shows for comics and manga, visible rows apart from hidden."""
    request_id = getattr(request.state, "request_id", None) or f"book-coverage:{uuid4()}"
    async with user_connection(request.app.state.db_pool, user.user_id, request_id,
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        rows = [dict(r) for r in await connection.fetch(ROWS_SQL)]
    # The database connection is released before any request to the source.
    books = classify(rows, now=datetime.now(timezone.utc))
    source = {"status": "NOT_ASKED"}
    pictured = None
    if check_source:
        if not source_check_enabled():
            source = {"status": "SWITCHED_OFF", "switch": SOURCE_CHECK_FLAG}
        else:
            # Visible books only: nothing is spent on rows hidden as out of scope.
            checked = await check_source_safely([b["edition_id"] for b in books
                                                 if b["edition_id"] and not b["hidden"]])
            pictured = checked.pop("pictured", None)
            source = checked
    gaps = [b for b in books if not b["hidden"] and (
        b["cover"] == "NONE" or (pictured is not None and b["cover"] == "OPEN_LIBRARY"
                                 and pictured.get(b["edition_id"]) is False))]
    return {"mode": "READ_ONLY", "summary": summarise(books, pictured), "source_check": source,
            "visible_without_cover": [{k: b[k] for k in ("catalogue_id", "system_code", "title", "number",
                                                         "cover", "edition_id", "in_stock")} for b in gaps[:200]],
            "note": "Publisher covers are shown whenever counted. Open Library covers are 'offered': the "
                    "browser asks Open Library for that exact edition's cover and shows the placeholder when "
                    "it has none; only the source check tells the two apart. Prices are eBay UK asking "
                    "prices for the exact ISBN, never sold prices. Nothing was changed."}


async def check_source_safely(edition_ids: list[str]) -> dict[str, Any]:
    try:
        checked = await check_source(edition_ids)
        return {"status": "PARTIAL" if checked["stopped"] else "COMPLETE", "terms": BOOKS_API_TERMS, **checked}
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.error("BOOK_COVER_SOURCE_CHECK_FAILED type=%s", type(exc).__name__)
        return {"status": "FAILED", "reason": type(exc).__name__}
