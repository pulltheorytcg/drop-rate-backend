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


async def reference_picture_response(request: Request, user: AuthenticatedUser, *, provider: str,
                                     system_code: str, language: str, key: str, size: str) -> Response:
    if (provider, system_code, language) != (fc.PROVIDER, fc.SYSTEM_CODE, fc.LANGUAGE):
        raise HTTPException(404, "Reference artwork not available")
    data = await copy_picture(request.app.state.db_pool, user.user_id, request.state.request_id, key,
                              fetch=size == "detail")
    if data is None:
        raise HTTPException(404, "Reference artwork not available")
    return Response(data, media_type="image/webp", headers={
        "Content-Disposition": "inline", "Cache-Control": "private, max-age=604800",
        "Vary": "Authorization", "X-Content-Type-Options": "nosniff"})


def parallels_for_card(parallels: list[dict], card_number: str) -> list[dict]:
    return [{"name": p["name"], "print_run": p.get("print_run"), "source_url": p["source_url"]}
            for p in parallels
            if p.get("numbers") is None or card_number in p["numbers"]]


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
