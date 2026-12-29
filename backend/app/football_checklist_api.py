"""Seller-facing pieces of the football checklist (football_checklist.py).

* ``GET /api/v1/catalogue-browser/football-parallels?key=x:...``: the parallels of the subset a
  chosen base/insert card belongs to (name, print run, source page), only those that exist for
  that card's number. The add form offers them; picking one fills parallel and print run.
* ``reference_picture_response``: the reference-image route's branch for R2-first keys. A card
  opened in the app (detail size) has its one front picture copied into our storage and served
  from our copy; grid tiles are served only from an existing copy, never fetched, so browsing a
  list never bulk-copies pictures. A blocked or failed fetch returns 404, which the app shows as
  "No official picture for this line yet".
* ``after_seller_add``: when a seller adds a card picked from this source, the reference key is
  linked to their new catalogue entry and that card's picture is copied (one picture, best effort).

A parallel never gets a picture here: only base and insert cards are catalogue rows, and the
only accepted address is the one the staged checklist holds for exactly that card.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import logging
import re
from typing import Annotated
from urllib.parse import urlencode
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.encoders import jsonable_encoder

from . import football_checklist as fc
from .auth import AuthenticatedUser, require_user
from .db import user_connection

log = logging.getLogger(__name__)
router = APIRouter(tags=["football-checklist"])
_KEY = re.compile(r"x:[a-f0-9]{64}")
_PROVIDER_ID = re.compile(r"sportscardchecklist:([1-9][0-9]{0,11})")
_SET_ID = re.compile(r"scc-([1-9][0-9]{0,9})")


def _ids(item: dict) -> tuple[int, int] | None:
    set_match = _SET_ID.fullmatch(str(item.get("set_id") or ""))
    card_match = _PROVIDER_ID.fullmatch(str(item.get("provider_id") or ""))
    if item.get("provider") != fc.PROVIDER or not set_match or not card_match:
        return None
    return int(set_match.group(1)), int(card_match.group(1))


def picture_path(record: dict) -> str | None:
    """reference_image_path for a browse/search row of this source (only if it has a picture)."""
    url = fc.picture_source_for(record)
    key = record.get("key")
    if not url or not isinstance(key, str) or not _KEY.fullmatch(key):
        return None
    from .catalogue_artwork import reference_version
    return "/api/v1/catalogue-browser/reference-image?" + urlencode({
        "provider": fc.PROVIDER, "system_code": fc.SYSTEM_CODE, "language": fc.LANGUAGE,
        "provider_id": key, "reference_kind": "r2", "v": reference_version(url)})


async def _resolve(connection, key: str) -> dict | None:
    from . import r2_first_service
    if not _KEY.fullmatch(key or ""):
        return None
    item = await r2_first_service.resolve(connection, key)
    return dict(item) if item and item.get("provider") == fc.PROVIDER else None


async def _picture_source(connection, set_id: int, checklist_id: int) -> str | None:
    url = await connection.fetchval("select tcg_private.football_checklist_picture_source($1,$2)",
                                    set_id, checklist_id)
    record = {"provider": fc.PROVIDER, "system_code": fc.SYSTEM_CODE, "set_id": f"scc-{set_id}",
              "details": {"image_source_url": url, "source_record_id": str(checklist_id)}}
    return url if url and fc.picture_source_for(record) == url else None


async def copy_picture(pool, user_id, request_id: str, key: str, *, fetch: bool = True,
                       storage=None, fetch_image=None) -> bytes | None:
    """Our stored copy of this one card's picture, copying it first when ``fetch`` is true."""
    from .object_storage import configured_object_storage
    from .r2_media import optimized_media_bytes
    from .recognition_images import reference_display_min_dimension, reference_image_bytes
    fetch_image = fetch_image or reference_image_bytes
    async with user_connection(pool, user_id, request_id) as connection:
        item = await _resolve(connection, key)
        ids = _ids(item) if item else None
        if ids is None:
            return None
        url = await _picture_source(connection, *ids)
        if url is None:
            return None
        mirror = await connection.fetchval("select tcg_private.football_checklist_picture_get($1)", ids[1])
    mirror = json.loads(mirror) if isinstance(mirror, str) else mirror
    store = storage or configured_object_storage()
    if store is None:
        return None
    if mirror and mirror.get("status") == "VERIFIED" and mirror.get("source_url") == url:
        try:
            return await asyncio.to_thread(store.read_verified_media, mirror["object_key"],
                                           expected_sha256=mirror["content_sha256"],
                                           expected_size=int(mirror["size_bytes"]))
        except Exception as exc:  # noqa: BLE001 - a missing copy is re-made below
            log.warning("FOOTBALL_PICTURE_READ_FAILED type=%s", type(exc).__name__)
    if not fetch:
        return None
    if mirror and mirror.get("status") == "RETRY" and mirror.get("next_retry_at"):
        retry_at = datetime.fromisoformat(str(mirror["next_retry_at"]))
        if retry_at > datetime.now(timezone.utc):
            return None
    error, receipt, content = None, None, None
    try:
        payload = await fetch_image(url, max_bytes=4_000_000, timeout_seconds=12.0)
        if payload is None:
            error = "SOURCE_UNAVAILABLE"
        else:
            content = await asyncio.to_thread(optimized_media_bytes, payload,
                                              min_dimension=reference_display_min_dimension(url))
            receipt = await asyncio.to_thread(store.put_verified_media, content)
            if receipt.get("verified") is not True:
                error, content = "STORAGE_NOT_VERIFIED", None
    except Exception as exc:  # noqa: BLE001 - the app shows its no-picture state instead
        log.warning("FOOTBALL_PICTURE_COPY_FAILED type=%s", type(exc).__name__)
        error, content = "IMAGE_OR_STORAGE_FAILURE", None
    async with user_connection(pool, user_id, request_id) as connection:
        await connection.fetchval(
            "select tcg_private.football_checklist_picture_record($1,$2,$3,$4,$5,$6,$7)",
            ids[0], ids[1], url, receipt["key"] if content else None,
            receipt["sha256"] if content else None, int(receipt["size_bytes"]) if content else None,
            error)
    return content


def is_picture_address(url: object) -> bool:
    """A checklist front-picture address on the one allowed host and path (no record needed)."""
    from urllib.parse import urlsplit
    if not isinstance(url, str):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if (parts.scheme != "https" or parts.hostname != fc.PICTURE_HOST or parts.netloc != fc.PICTURE_HOST
            or parts.query or parts.fragment or not fc._PICTURE_PATH.fullmatch(parts.path or "")):  # noqa: SLF001
        return False
    from .catalogue_browser import provider_reference_artwork_url
    return provider_reference_artwork_url(url, fc.PROVIDER, fc.SYSTEM_CODE)


def _plain(value: object) -> str:
    return " ".join(str(value or "").split()).casefold()


def _run(value: object) -> int | None:
    try:
        number = int(str(value).strip()) if value not in (None, "") else None
    except ValueError:
        return -1
    return number if number and number > 0 else None


def exact_card(seller: object, reference: object) -> bool:
    """The seller's card is exactly the checklist card: same player, number, parallel and print run.

    The checklist pictures base and insert cards only; a parallel picked from the
    list (or typed) differs here, so it never shows the base card's picture.
    """
    if not isinstance(seller, dict) or not isinstance(reference, dict):
        return False
    for field in ("subject_name", "card_number", "parallel"):
        if not _plain(seller.get(field)) or _plain(seller.get(field)) != _plain(reference.get(field)):
            return False
    return _run(seller.get("print_run")) == _run(reference.get("print_run"))


LINKED_SQL = """select pr.catalogue_id,pr.attributes->>'reference_key' as reference_key,
 pr.attributes->'sports_card' as sports_card
 from tcg.catalogue_product_profiles pr join tcg.catalogue_products p on p.id=pr.catalogue_id
 where pr.catalogue_id=any($1::uuid[]) and pr.system_code='SPORTS_CARDS' and p.product_type='CARD'
   and pr.attributes->>'reference_provider'='sportscardchecklist'
   and pr.attributes->>'reference_key' ~ '^x:[a-f0-9]{64}$'"""


async def linked_pictures(connection, catalogue_ids) -> dict:
    """{catalogue_id: picture} for football cards linked to exactly their checklist card.

    picture = {"key", "set_id", "checklist_id", "source_url", "copied"}; ``copied`` says our
    VERIFIED copy of exactly that address exists. Read only; never fetches a picture. A card
    whose link cannot be checked now (catalogue snapshot cold, ...) is simply left out.
    """
    ids = [cid for cid in dict.fromkeys(catalogue_ids or []) if cid]
    if not ids:
        return {}
    found = {}
    for row in await connection.fetch(LINKED_SQL, ids):
        try:
            sports = row["sports_card"]
            sports = json.loads(sports) if isinstance(sports, str) else sports
            item = await _resolve(connection, row["reference_key"])
            ids_pair = _ids(item) if item else None
            if ids_pair is None or not exact_card(sports, item.get("sports_card")):
                continue
            url = await _picture_source(connection, *ids_pair)
            if url is None or not is_picture_address(url):
                continue
            mirror = await connection.fetchval("select tcg_private.football_checklist_picture_get($1)", ids_pair[1])
            mirror = json.loads(mirror) if isinstance(mirror, str) else (mirror or {})
            found[row["catalogue_id"]] = {
                "key": row["reference_key"], "set_id": ids_pair[0], "checklist_id": ids_pair[1],
                "source_url": url,
                "copied": mirror.get("status") == "VERIFIED" and mirror.get("source_url") == url}
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - no picture this time, never a failed screen or sale
            log.warning("FOOTBALL_LINKED_PICTURE_UNAVAILABLE type=%s", type(exc).__name__)
    return found


async def exact_linked_picture(connection, catalogue_id) -> dict | None:
    return (await linked_pictures(connection, [catalogue_id])).get(catalogue_id)


async def cardsight_fallback(request: Request, user: AuthenticatedUser, key: str, size: str) -> Response | None:
    """CardSight's picture for a checklist card whose own picture could not be served, or None when
    the switches are off (tiles need the grid switch) or the key is not one of our cards."""
    from . import football_cardsight_api as live_api
    from . import football_cardsight_live as live
    config = live.LiveConfig.from_env()
    if not (config.pictures and config.api_key) or (size == "grid" and not config.grid_pictures):
        return None
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        record = await live_api._record(connection, key)
        if record is None:
            return None
        return await live_api.picture_for(connection, record)


async def reference_picture_response(request: Request, user: AuthenticatedUser, *, provider: str,
                                     system_code: str, language: str, key: str, size: str) -> Response:
    if (provider, system_code, language) != (fc.PROVIDER, fc.SYSTEM_CODE, fc.LANGUAGE):
        raise HTTPException(404, "Reference artwork not available")
    data = await copy_picture(request.app.state.db_pool, user.user_id, request.state.request_id, key,
                              fetch=size == "detail")
    if data is None:
        # No copy of the checklist's own picture (the source has none we may fetch, or it is
        # blocked): CardSight's picture of exactly this card, if that switch is on. Its misses
        # stay a 404 and its passing faults a 502 with Retry-After, as on its own route.
        live = await cardsight_fallback(request, user, key, size)
        if live is not None:
            return live
        raise HTTPException(404, "Reference artwork not available")
    return Response(data, media_type="image/webp", headers={
        "Content-Disposition": "inline", "Cache-Control": "private, max-age=604800",
        "Vary": "Authorization", "X-Content-Type-Options": "nosniff"})


def parallels_for_card(parallels: list[dict], card_number: str, *, linking: bool | None = None) -> list[dict]:
    """The parallels a seller may pick for one card. Entries recorded by parallel linking
    (football_parallel_links.LINK_VIA) are offered only while that switch is on; duplicate-page
    aliases are never a parallel."""
    from .football_parallel_links import KIND_ALIAS, LINK_VIA
    linking = fc.parallel_linking_enabled() if linking is None else linking
    return [{"name": p["name"], "print_run": p.get("print_run"), "source_url": p["source_url"]}
            for p in parallels
            if p.get("kind") != KIND_ALIAS and (linking or p.get("via") != LINK_VIA)
            and (p.get("numbers") is None or card_number in p["numbers"])]


@router.get("/api/v1/catalogue-browser/football-parallels")
async def football_parallels(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)],
                             key: Annotated[str, Query(max_length=80)]):
    # Checked here, not in the Query pattern: a malformed key is "not found", never a 422.
    if not re.fullmatch(r"x:[a-f0-9]{64}", key):
        raise HTTPException(404, "Football checklist reference not found")
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        item = await _resolve(connection, key)
        ids = _ids(item) if item else None
        if ids is None:
            raise HTTPException(404, "Football checklist reference not found")
        value = await connection.fetchval("select tcg_private.football_checklist_parallels($1)", ids[0])
    parallels = json.loads(value) if isinstance(value, str) else (value or [])
    return jsonable_encoder({"items": parallels_for_card(parallels, str(item.get("card_number") or ""))})


async def after_seller_add(pool, user_id, request_id: str, *, catalogue_id, reference_key: str,
                           sports_card: dict) -> bool:
    """Link the reference and copy its one picture. Never fails the seller's add."""
    try:
        async with user_connection(pool, user_id, request_id) as connection:
            item = await _resolve(connection, reference_key)
            prefill = (item or {}).get("sports_card") or {}
            same = (item is not None
                    and str(prefill.get("subject_name") or "").casefold() == str(sports_card.get("subject_name") or "").casefold()
                    and str(prefill.get("card_number") or "").casefold() == str(sports_card.get("card_number") or "").casefold())
            if not same:
                return False
            await connection.fetchval("select tcg_private.football_checklist_link_reference($1,$2)",
                                      UUID(str(catalogue_id)), reference_key)
        await copy_picture(pool, user_id, request_id, reference_key)
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning("FOOTBALL_REFERENCE_LINK_FAILED type=%s", type(exc).__name__)
        return False


# --------------------------------------------------------------------------- founder (20 Dec 2026)

def _admin_reader(connection):
    """A stage reader on one read-only connection (SELECT through the security-definer reads)."""
    class Reader:
        async def seasons_state(self):
            value = await connection.fetchval("select tcg_private.football_checklist_seasons_get()")
            value = json.loads(value) if isinstance(value, str) else (value or [])
            return {item["season"]: item for item in value}

        async def staged_lines(self, seasons):
            lines = []
            for season in seasons:
                after = ""
                while True:
                    rows = await connection.fetch(
                        "select line_slug, line from tcg_private.football_checklist_staged_lines($1,$2,50)",
                        season, after)
                    if not rows:
                        break
                    lines.extend(json.loads(r["line"]) if isinstance(r["line"], str) else r["line"] for r in rows)
                    after = rows[-1]["line_slug"]
            return lines
    return Reader()


async def _hides_or_none(connection):
    from . import football_line_hides as hides
    try:
        async with connection.transaction():
            return await hides.active(connection)
    except hides.MigrationMissing:
        return None


@router.get("/api/v1/founder/football-checklist/parallel-linking/dry-run")
async def parallel_linking_dry_run(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)],
                                   include_hides: bool = True):
    """Founders: what publishing with parallel linking would change, per line, and which held
    seasons would re-enter if allowed. Read-only snapshot: writes nothing, publishes nothing."""
    from .access_control import require_platform_admin
    from . import football_line_hides as hides
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id,
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        other_bytes = int(await connection.fetchval("""
            select coalesce(sum(raw_bytes),0) from tcg_private.r2_first_catalogue_publications
            where active and (provider,system_code,language)<>($1,$2,$3)
            """, fc.PROVIDER, fc.SYSTEM_CODE, fc.LANGUAGE) or 0)
        hidden = (await _hides_or_none(connection) or {}) if include_hides and hides.enabled() else {}
        report = await fc.dry_run_report(_admin_reader(connection), other_bytes=other_bytes,
                                         hidden=hidden, linking=True)
    return jsonable_encoder({**report, "switch": fc.PARALLEL_LINKING_FLAG,
                             "switch_enabled": fc.parallel_linking_enabled(),
                             "hides_switch_enabled": hides.enabled()})


@router.get("/api/v1/founder/football-checklist/line-hides/dry-run")
async def line_hides_dry_run(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)]):
    """Founders: every staged line matching an approved non-UK category, with row counts.
    Read-only snapshot: writes nothing."""
    from .access_control import require_platform_admin
    from . import football_line_hides as hides
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id,
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        reader = _admin_reader(connection)
        state = await reader.seasons_state()
        lines = await reader.staged_lines(sorted(state))
        current = await _hides_or_none(connection)
    plan = await asyncio.to_thread(hides.dry_run, lines, state, (current or {}).keys())
    return jsonable_encoder({**plan, "writes": "NONE", "migration_applied": current is not None,
                             "confirm_word": hides.CONFIRM_WORD, "switch": hides.FLAG,
                             "switch_enabled": hides.enabled()})


@router.post("/api/v1/founder/football-checklist/line-hides/apply")
async def line_hides_apply(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)],
                           confirm: Annotated[str, Query(max_length=64)] = ""):
    """Founders: write a hide row for every line the dry run includes (published seasons only).
    Needs the confirm word. Idempotent; a line a seller holds a card of is refused. Showing or
    hiding still waits for TCG_FOOTBALL_CHECKLIST_LINE_HIDES_ENABLED and the next publication."""
    from .access_control import require_platform_admin
    from . import football_line_hides as hides
    if confirm != hides.CONFIRM_WORD:
        raise HTTPException(400, "Confirm word required: " + hides.CONFIRM_WORD)
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        await require_platform_admin(connection)
        reader = _admin_reader(connection)
        state = await reader.seasons_state()
        lines = await reader.staged_lines(sorted(state))
        try:
            current = await hides.active(connection)
        except hides.MigrationMissing:
            raise HTTPException(409, "Migration 20261220130000 is not applied") from None
        plan = await asyncio.to_thread(hides.dry_run, lines, state, current.keys())
        async with connection.transaction():
            result = await hides.apply(connection, plan, confirm=confirm)
    return jsonable_encoder({**result, "planned_lines": plan["lines"], "planned_rows": plan["rows"]})


@router.post("/api/v1/founder/football-checklist/line-hides/restore")
async def line_hides_restore(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)],
                             season: Annotated[str, Query(max_length=10)],
                             line_slug: Annotated[str, Query(max_length=160)],
                             note: Annotated[str, Query(max_length=200)] = ""):
    """Founders: show one hidden line again (the hide row is kept, marked restored)."""
    from .access_control import require_platform_admin
    from . import football_line_hides as hides
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        await require_platform_admin(connection)
        try:
            await hides.active(connection)
        except hides.MigrationMissing:
            raise HTTPException(409, "Migration 20261220130000 is not applied") from None
        restored = await hides.restore(connection, season, line_slug, note or "restored by founder")
    return {"restored": restored, "season": season, "line_slug": line_slug}
