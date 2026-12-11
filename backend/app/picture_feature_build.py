"""Fill the reader's picture feature store from the card library (7 Dec 2026, feature cache option A).

The reader keeps each library picture's features on its volume (tools/ocr_reader/feature_cache.py), so
a picture pick downloads nothing. This founder job sends the library's picture URLs to the reader in
batches of BATCH (POST /v1/features/build) and waits for each batch to finish before the next. The reader
builds one picture at a time and pauses while any scan read is in flight, so building never slows a
seller. Read only toward the database (one SELECT on tcg.reference_cards, paged by URL); the place it
reached is kept in a private job-state record, so a restart carries on where it stopped. Later runs top up
new library rows (pictures already stored are skipped by the reader).

Passes (7 Dec 2026): a pass that finished (DONE) is followed by a new pass from the first URL, so the
pictures the reader could not fetch in it (the slow One Piece site's large pictures timed out) are tried
again; stored ones are skipped. POST .../build?from_start=true starts a new pass at once (a stopped pass
included). Each pass counts what the reader could not fetch ("not_fetched").

Founder routes: GET  /api/v1/founder/recognition/picture-cache        (progress and the reader's store)
                POST /api/v1/founder/recognition/picture-cache/build  (start or resume, in the background)
                POST /api/v1/founder/recognition/picture-cache/compact?dry_run=  (11 Dec: float32 positions
                     to float16, after the reader's match replay agrees; dry run by default)
                POST /api/v1/founder/recognition/picture-cache/prune?dry_run=&max_remove=  (11 Dec: remove the
                     files of pictures no longer in the library; dry run by default, then at most max_remove)
The two maintenance jobs run on the reader (tools/ocr_reader/feature_maintain.py); their result is in the GET.
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request

from .access_control import require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .settings import get_settings

log = logging.getLogger(__name__)

BATCH = 500
POLL_S = 10.0
STATE_NAME = "picture-cache-build"
URLS_SQL = """
select distinct image_url from tcg.reference_cards
where image_url like 'https://%' and image_url > $1
order by image_url limit $2
"""
COUNT_SQL = "select count(distinct image_url) from tcg.reference_cards where image_url like 'https://%'"
# 11 Dec 2026: every picture the library still has (the reference cards and the fingerprint references), for prune.
KEEP_URLS_SQL = """
select image_url from tcg.reference_cards where image_url like 'https://%'
union
select image_url from tcg.recognition_provider_reference_fingerprints where image_url like 'https://%'
"""


def feature_key(url: str) -> str:
    """The reader's file name for a picture (tools/ocr_reader/feature_cache.key)."""
    import hashlib  # noqa: PLC0415
    return hashlib.sha1(str(url).encode("utf-8")).hexdigest()

_running: dict[str, Any] = {"task": None}


def _storage():
    from .object_storage import ObjectStorageError, configured_object_storage  # noqa: PLC0415
    try:
        return configured_object_storage()
    except ObjectStorageError:
        return None


async def load_state() -> dict[str, Any]:
    storage = _storage()
    data = await asyncio.to_thread(storage.read_job_state, STATE_NAME) if storage else None
    return json.loads(data) if data else {"after": "", "sent": 0, "batches": 0}


async def save_state(state: dict[str, Any]) -> None:
    storage = _storage()
    if storage is not None:
        await asyncio.to_thread(storage.put_job_state, STATE_NAME, json.dumps(state, default=str).encode("utf-8"))


async def reader(settings: Any, method: str, path: str, body: Any = None) -> tuple[int, dict[str, Any]]:
    import httpx  # noqa: PLC0415
    async with httpx.AsyncClient(timeout=30.0) as client:
        response = await client.request(method, str(settings.ocr_reader_url).rstrip("/") + path, json=body,
                                        headers={"X-OCR-Reader-Key": str(settings.ocr_reader_secret)})
    try:
        return response.status_code, response.json()
    except ValueError:
        return response.status_code, {}


def new_pass(state: dict[str, Any]) -> dict[str, Any]:
    """The next pass from the first URL; what earlier passes sent stays counted."""
    return {**state, "after": "", "pass": int(state.get("pass") or 1) + 1, "pass_sent": 0, "not_fetched": 0,
            "why": None}


async def run_build(pool: Any, actor: UUID, settings: Any = None, *, sleep=asyncio.sleep,
                    call_reader=None, max_batches: int | None = None, from_start: bool = False) -> dict[str, Any]:
    """Page every library picture URL to the reader, BATCH at a time, resuming from the saved place;
    after a finished pass (or with ``from_start``), a new pass from the first URL."""
    settings = settings or get_settings()
    call_reader = call_reader or (lambda method, path, body=None: reader(settings, method, path, body))
    state = await load_state()
    if from_start or state.get("status") == "DONE":
        state = new_pass(state)
    state.update(started_at=datetime.now(timezone.utc).isoformat(), status="RUNNING")
    batches = 0
    while max_batches is None or batches < max_batches:
        async with user_connection(pool, actor, f"picture-cache-build:{uuid4()}", readonly_snapshot=True) as connection:
            await require_platform_admin(connection)
            urls = [r["image_url"] for r in await connection.fetch(URLS_SQL, state.get("after") or "", BATCH)]
        if not urls:
            state["status"] = "DONE"
            break
        status, reply = await call_reader("POST", "/v1/features/build", {"urls": urls})
        if status == 409 and reply.get("error") == "BUSY":
            await sleep(POLL_S)
            continue
        if status != 202:
            state.update(status="STOPPED", why=f"reader answered {status} {reply.get('error') or ''}".strip())
            break
        while True:                                     # wait for this batch to finish on the reader
            await sleep(POLL_S)
            _, progress = await call_reader("GET", "/v1/features/status")
            build = progress.get("build") or {}
            if build.get("state") in ("DONE", "FAILED", "IDLE"):
                state["last_batch"] = build.get("result")
                break
        if (state.get("last_batch") or {}).get("stopped") == "DISK_FULL":
            # 7 Dec 2026: the volume is at its limit (90% by default). Stop cleanly; nothing is removed,
            # and scans still score every reference (a picture not stored is downloaded, as before).
            state.update(status="STOPPED", why="the feature volume is at its disk limit")
            break
        state.update(after=urls[-1], sent=int(state.get("sent") or 0) + len(urls),
                     pass_sent=int(state.get("pass_sent") or 0) + len(urls),
                     not_fetched=int(state.get("not_fetched") or 0) + int((state.get("last_batch") or {}).get("not_fetched") or 0),
                     batches=int(state.get("batches") or 0) + 1)
        batches += 1
        await save_state(state)
    state["finished_at"] = datetime.now(timezone.utc).isoformat()
    await save_state(state)
    log.warning("PICTURE_CACHE_BUILD status=%s sent=%s", state.get("status"), state.get("sent"))
    return state


def start(pool: Any, actor: UUID, settings: Any = None, from_start: bool = False) -> bool:
    task = _running.get("task")
    if task is not None and not task.done():
        return False

    async def guarded():
        try:
            await run_build(pool, actor, settings, from_start=from_start)
        except Exception as exc:  # noqa: BLE001
            log.error("PICTURE_CACHE_BUILD_FAILED type=%s", type(exc).__name__)
    _running["task"] = asyncio.get_running_loop().create_task(guarded())
    return True


router = APIRouter(prefix="/api/v1/founder/recognition/picture-cache", tags=["recognition"],
                   dependencies=[Depends(require_platform_admin_request)])


@router.get("")
async def picture_cache_status(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    settings = get_settings()
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id,
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        library = await connection.fetchval(COUNT_SQL)
    try:
        _, store = await reader(settings, "GET", "/v1/features/status")
    except Exception:  # noqa: BLE001
        store = None
    task = _running.get("task")
    return {"library_pictures": library, "progress": await load_state(), "reader": store,
            "running": bool(task is not None and not task.done())}


@router.post("/build", status_code=202)
async def picture_cache_build(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)],
                              from_start: bool = False) -> dict:
    settings = get_settings()
    if not settings.ocr_reader_url or not settings.ocr_reader_secret:
        raise HTTPException(status_code=409, detail="The free reader is not configured")
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id,
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
    if not start(request.app.state.db_pool, UUID(str(user.user_id)), settings, from_start=from_start):
        raise HTTPException(status_code=409, detail="The picture cache build is already running")
    return {"started": True, "from_start": from_start}


async def _admin_and_reader(request: Request, user: AuthenticatedUser) -> Any:
    settings = get_settings()
    if not settings.ocr_reader_url or not settings.ocr_reader_secret:
        raise HTTPException(status_code=409, detail="The free reader is not configured")
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id,
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
    return settings


def _answer(status: int, reply: dict[str, Any]) -> dict:
    if status != 202:
        raise HTTPException(status_code=409, detail=f"The reader answered {status} {reply.get('error') or ''}".strip())
    return reply


@router.post("/compact", status_code=202)
async def picture_cache_compact(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)],
                                dry_run: bool = True) -> dict:
    settings = await _admin_and_reader(request, user)
    status, reply = await reader(settings, "POST", "/v1/features/maintain", {"action": "compact", "dry_run": dry_run})
    return _answer(status, reply)


@router.post("/prune", status_code=202)
async def picture_cache_prune(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)],
                              dry_run: bool = True, max_remove: int = 0) -> dict:
    settings = await _admin_and_reader(request, user)
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id,
                               readonly_snapshot=True) as connection:
        urls = [r["image_url"] for r in await connection.fetch(KEEP_URLS_SQL)]
    keep = sorted({feature_key(u) for u in urls})
    status, reply = await reader(settings, "POST", "/v1/features/maintain",
                                 {"action": "prune", "dry_run": dry_run, "max_remove": max(0, max_remove),
                                  "keep_keys": keep})
    return {**_answer(status, reply), "keep_keys": len(keep)}
