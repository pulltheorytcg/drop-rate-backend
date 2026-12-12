"""The reader's nearest-picture indexes for the free scanner's recipe R7c (Plan 25, R7c live part 1, 12 Dec 2026).

R7c (the recipe the pre-registered scoring 2 passed on 12 Dec 2026) starts from the reader's nearest library pictures
over one game's whole gallery (tools/ocr_reader/nearest.py). Until now only the scan bench built those indexes, in the
reader's memory, so a reader restart dropped them. This module asks the reader to build one index per game from the
SAME picture list the bench uses (GALLERY_URLS_SQL, copied from tools/picture_benchmark_readonly/scan_bench.py), and
to keep each game's list on its volume so it rebuilds them itself when it starts.

Founder only:
    GET  /api/v1/founder/recognition/reader-indexes   each game: the library's picture count, the reader's state
                                                       (READY / QUEUED / BUILDING / FAILED / missing), rows, missing,
                                                       time paused for live reads; all_ready
    POST /api/v1/founder/recognition/reader-indexes   send every game's list to the reader, queued, with "persist"

TCG_R7C_READER_INDEXES (off by default) gates the POST: off, nothing is sent and the reader keeps no list, so it
starts exactly as before. The GET only reads (the library counts and the reader's own status).

Bounds: six games and about 68,300 pictures today (Pokémon 33,752), under the reader's MAX_INDEXES (6) and MAX_ROWS
(160,000), about 50 MB at float16. The reader refuses the whole request (and changes nothing) when a limit would be
passed. Builds stand aside while live reads run; the GET shows how long each has paused.
"""
from __future__ import annotations

import logging
from typing import Annotated, Any
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request

from .access_control import require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .settings import get_settings

log = logging.getLogger(__name__)

# The bench's picture list (scan_bench.GALLERY_URLS_SQL) and its games (scan_bench.VOTE_GAMES_SQL), unchanged.
GALLERY_URLS_SQL = ("select distinct image_url from tcg.reference_cards "
                    "where image_url like 'https://%' and system_code = $1")
GAMES_SQL = ("select distinct system_code from tcg.reference_cards "
             "where image_url like 'https://%' and system_code is not null order by 1")
COUNTS_SQL = ("select system_code, count(distinct image_url) as pictures from tcg.reference_cards "
              "where image_url like 'https://%' and system_code is not null group by 1 order by 1")
STATUS_TIMEOUT_S = 10.0
SEND_TIMEOUT_S = 120.0       # about 7 MB of addresses for six games


def enabled(settings: Any = None) -> bool:
    settings = settings or get_settings()
    return bool(getattr(settings, "r7c_reader_indexes_enabled", False))


def reader_configured(settings: Any) -> bool:
    """The reader's address and a real key (the rule free_number_reader.enabled uses, without its shadow switch)."""
    key = str(getattr(settings, "ocr_reader_secret", None) or "")
    return bool(getattr(settings, "ocr_reader_url", None)) and len(key) >= 32 and "${{" not in key and "}}" not in key


async def reader_call(settings: Any, method: str, path: str, body: Any = None,
                      timeout: float = STATUS_TIMEOUT_S) -> tuple[int, dict[str, Any]]:
    """(status, body) from the internal reader; (0, {"error": ...}) when it cannot be reached."""
    import httpx  # noqa: PLC0415
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.request(method, str(settings.ocr_reader_url).rstrip("/") + path,
                                             headers={"X-OCR-Reader-Key": str(settings.ocr_reader_secret)},
                                             json=body)
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        return response.status_code, payload if isinstance(payload, dict) else {}
    except Exception as exc:  # noqa: BLE001 - reported, never raised
        return 0, {"error": type(exc).__name__}


def report(library: dict[str, int], reader: dict[str, Any]) -> dict[str, Any]:
    """Per game: the library's count beside the reader's index. READY means READY for this many pictures (the bench's
    own test: an index built from an older list is "STALE")."""
    games: dict[str, Any] = {}
    for game in sorted(set(library) | set(reader)):
        index = reader.get(game) or {}
        state = index.get("state") or "MISSING"
        if state == "READY" and game in library and index.get("urls") != library[game]:
            state = "STALE"
        games[game] = {"library_pictures": library.get(game), "state": state,
                       **{k: index.get(k) for k in ("urls", "rows", "missing", "seconds", "megabytes", "paused_s",
                                                    "persisted", "restored")}}
    ready = [g for g in library if games[g]["state"] == "READY"]
    return {"games": games, "ready": sorted(ready), "all_ready": bool(library) and len(ready) == len(library)}


router = APIRouter(prefix="/api/v1/founder/recognition", tags=["recognition"],
                   dependencies=[Depends(require_platform_admin_request)])


def _request_id(request: Request) -> str:
    return getattr(request.state, "request_id", None) or f"reader-indexes:{uuid4()}"


@router.get("/reader-indexes")
async def reader_indexes(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Read only: the library's pictures per game and the reader's indexes."""
    settings = get_settings()
    async with user_connection(request.app.state.db_pool, user.user_id, _request_id(request),
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        library = {str(r["system_code"]): int(r["pictures"]) for r in await connection.fetch(COUNTS_SQL)}
    if not reader_configured(settings):
        return {"enabled": enabled(settings), "reader": "NOT_CONFIGURED", **report(library, {})}
    status, body = await reader_call(settings, "GET", "/v1/features/index")
    reader = (body.get("indexes") or {}) if status == 200 else {}
    return {"enabled": enabled(settings), "reader": "OK" if status == 200 else f"HTTP_{status}",
            "feature_cache": body.get("enabled") if status == 200 else None, **report(library, reader)}


async def gallery_lists(connection: Any) -> dict[str, list[str]]:
    """Every game's picture list (the bench's). Quick reads: the caller closes the transaction before the reader."""
    games = [str(r["system_code"]) for r in await connection.fetch(GAMES_SQL)]
    return {game: [str(r["image_url"]) for r in await connection.fetch(GALLERY_URLS_SQL, game)] for game in games}


@router.post("/reader-indexes", status_code=202)
async def build_reader_indexes(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Send every game's picture list to the reader, to build in turn and keep across restarts."""
    settings = get_settings()
    if not enabled(settings):
        raise HTTPException(status_code=409, detail="TCG_R7C_READER_INDEXES is off")
    if not reader_configured(settings):
        raise HTTPException(status_code=409, detail="The reader is not configured")
    async with user_connection(request.app.state.db_pool, user.user_id, _request_id(request),
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        lists = await gallery_lists(connection)
    # Outside any transaction (11 Dec bench crash: the database ends a transaction idle for 10 s).
    body = {"indexes": [{"name": game, "urls": urls} for game, urls in lists.items() if urls], "persist": True}
    status, reply = await reader_call(settings, "POST", "/v1/features/indexes", body, timeout=SEND_TIMEOUT_S)
    log.warning("R7C_READER_INDEXES_SENT status=%s games=%s pictures=%s", status, len(body["indexes"]),
                sum(len(i["urls"]) for i in body["indexes"]))
    if status != 202:
        raise HTTPException(status_code=502 if status == 0 else 409,
                            detail={"reader_status": status, "reader": {k: reply.get(k) for k in ("error", "index")}})
    return {"sent": {game: len(urls) for game, urls in lists.items() if urls}, "reader": reply}
