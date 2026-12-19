"""Yu-Gi-Oh! card pictures copied once into our private storage, run from the API.

YGOPRODeck asks that card pictures are downloaded once and hosted by the user,
never linked (https://ygoprodeck.com/api-guide/). This is the live-service form
of ``backend/scripts/copy_yugioh_pictures.py`` (4 Dec 2026):

* Founder routes: a dry run, an apply that needs the confirm word
  COPY-YUGIOH-PICTURES, and a status (copied / total / bytes / last error).
* One run at a time, as a background task inside the API. Progress lives in
  private storage (``job-state/yugioh-pictures.json``), saved every 25
  pictures, so a deploy restart resumes: the five-minute catalogue worker
  restarts an unfinished run. No database table, no migration.
* The same guards as the script: at most 2 GB stored, at most 8 picture
  requests a second, one request at a time, only YGOPRODeck's picture host
  and the card's own ID, JPEG at most 2 MB, stored as a bounded WebP in the
  private media area.
* The catalogue shows each copied picture from the same progress record
  (partial is fine): a short-lived signed link, never the YGOPRODeck URL.

* Automatic mode (``TCG_YUGIOH_PICTURES_AUTO_ENABLED``, default off). Without
  it the copy runs only when a founder starts it, a stopped run stays stopped,
  and a card released after the copy finished never gets a picture. With it
  the same five-minute worker starts the first run, retries a stopped or
  interrupted run after an hour, and looks again a week after a finished run
  for cards not yet copied (new releases and earlier failures). Every run
  still asks only for pictures we do not hold: each is downloaded once. A run
  stopped by the storage ceiling is never restarted automatically, and the
  operator bulk hold pauses automatic starts.

Catalogue display only: never listing photos, Shopify images or proof of a
seller's copy. Nothing is deleted.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from .auth import AuthenticatedUser, require_user

log = logging.getLogger(__name__)

CONFIRM_WORD = "COPY-YUGIOH-PICTURES"
CARDINFO_URL = "https://db.ygoprodeck.com/api/v7/cardinfo.php"
PICTURE_URL = re.compile(r"https://images\.ygoprodeck\.com/images/cards/([1-9][0-9]{0,11})\.jpg\Z")
MAX_PICTURE_BYTES = 2_000_000
MAX_STORED_BYTES = 2_000_000_000
RATE_PER_SECOND = 8
SAVE_EVERY = 25
# Catalogue size (4 Dec 2026). YGOPRODeck serves 813 x 1185; the catalogue
# shows a card at most 220 CSS px tall, about 660 px on a 3x phone screen.
# 480 x 700 at quality 82 averages about 65 KB, against 148 KB at full size.
PICTURE_BOX = (480, 700)
PICTURE_QUALITY = 82
# Encoding and the verified storage write (check, write, read back) run in
# parallel; YGOPRODeck still sees one request at a time, at most 8 a second.
STORE_WORKERS = 4
ESTIMATED_PICTURE_BYTES = 65_000
STATE = "yugioh-pictures"
PRINTINGS = "yugioh-picture-printings"
LEASE = timedelta(minutes=3)
USER_AGENT = "DropRateCatalogue/1.0 (one-off reference picture copy)"
DISPLAY_REFRESH_SECONDS = 300
AUTO_FLAG = "TCG_YUGIOH_PICTURES_AUTO_ENABLED"
AUTO_RETRY = timedelta(hours=1)     # after a stopped or interrupted run
AUTO_RECHECK = timedelta(days=7)    # after a finished run: new releases, earlier failures

_task: asyncio.Task | None = None
_instance = str(uuid4())


class CopyStopped(RuntimeError):
    pass


def auto_enabled() -> bool:
    import os
    return os.getenv(AUTO_FLAG, "false").strip().lower() in {"1", "true", "yes"}


def pictures_from_cardinfo(payload) -> dict[str, str]:
    """{card ID: picture URL} for each card's main picture on YGOPRODeck's host."""
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list) or not payload["data"]:
        raise CopyStopped("YGOPRODeck card list is empty or malformed")
    pictures = {}
    for card in payload["data"]:
        if not isinstance(card, dict):
            continue
        card_id = str(card.get("id") or "")
        images = card.get("card_images")
        if not card_id.isdigit() or not isinstance(images, list):
            continue
        for image in images:
            if not isinstance(image, dict) or str(image.get("id")) != card_id:
                continue
            match = PICTURE_URL.fullmatch(str(image.get("image_url") or ""))
            if match and match.group(1) == card_id:
                pictures[card_id] = match.group(0)
            break
    if not pictures:
        raise CopyStopped("No YGOPRODeck card pictures were found")
    return pictures


def printings_from_cardinfo(payload, pictures) -> dict[str, str]:
    """{catalogue provider_id: card ID}, computed exactly as the catalogue import does."""
    from .r2_first_sources import SourceError, normalize_ygoprodeck
    result = {}
    for card in payload["data"]:
        card_id = str(card.get("id") or "") if isinstance(card, dict) else ""
        if card_id not in pictures:
            continue
        try:
            records = normalize_ygoprodeck({"data": [card]})
        except SourceError:
            continue
        for record in records:
            result[record["provider_id"]] = card_id
    return result


def check_picture(url: str, status: int, content_type: str, data: bytes) -> None:
    if not PICTURE_URL.fullmatch(url):
        raise CopyStopped("Picture URL is not on YGOPRODeck's picture host")
    if status != 200:
        raise ValueError(f"HTTP {status}")
    if content_type.split(";")[0].strip().lower() != "image/jpeg":
        raise ValueError("not a JPEG")
    if not 0 < len(data) <= MAX_PICTURE_BYTES or not data.startswith(b"\xff\xd8"):
        raise ValueError("picture size or format is wrong")


def catalogue_webp(data: bytes) -> bytes:
    """A bounded, EXIF-free WebP of one card picture at catalogue size."""
    import io

    from PIL import ImageOps

    from .recognition_images import _open_image
    image, _, _ = _open_image(data, min_dimension=200)
    image = ImageOps.exif_transpose(image).convert("RGB")
    image.thumbnail(PICTURE_BOX)
    output = io.BytesIO()
    image.save(output, "WEBP", quality=PICTURE_QUALITY, method=4)
    webp = output.getvalue()
    if not webp or len(webp) > MAX_PICTURE_BYTES:
        raise ValueError("encoded picture size is wrong")
    return webp


def _storage():
    from .object_storage import configured_object_storage
    storage = configured_object_storage()
    if storage is None:
        raise HTTPException(503, "Private storage is not configured")
    return storage


async def read_state(storage) -> dict:
    raw = await asyncio.to_thread(storage.read_job_state, STATE)
    if raw is None:
        return {"status": "NEVER_RUN", "copied": {}, "failed": {}, "stored_bytes": 0, "total": None}
    state = json.loads(raw)
    if not isinstance(state.get("copied"), dict) or not isinstance(state.get("stored_bytes"), int):
        raise CopyStopped("The stored progress record is not one this job wrote")
    state.setdefault("failed", {})
    return state


async def save_state(storage, state: dict) -> None:
    state["saved_at"] = datetime.now(timezone.utc).isoformat()
    await asyncio.to_thread(storage.put_job_state, STATE,
                            json.dumps(state, sort_keys=True, separators=(",", ":")).encode())


def _lease_held_elsewhere(state: dict, now: datetime) -> bool:
    if state.get("status") != "RUNNING" or state.get("instance") in (None, _instance):
        return False
    try:
        beat = datetime.fromisoformat(state.get("saved_at") or "")
    except ValueError:
        return False
    return now - beat < LEASE


async def run_copy(storage, *, client=None, sleep=asyncio.sleep, clock=time.monotonic) -> dict:
    """Copy every picture not yet copied. Resumes from the stored progress record."""
    import httpx

    state = await read_state(storage)
    owned = client is None
    client = client or httpx.AsyncClient(timeout=30, follow_redirects=False,
                                         headers={"User-Agent": USER_AGENT})
    try:
        response = await client.get(CARDINFO_URL)
        if response.status_code != 200:
            raise CopyStopped(f"YGOPRODeck card list returned HTTP {response.status_code}")
        payload = response.json()
        pictures = pictures_from_cardinfo(payload)
        printings = printings_from_cardinfo(payload, pictures)
        del payload
        await asyncio.to_thread(storage.put_job_state, PRINTINGS,
                                json.dumps(printings, separators=(",", ":")).encode())
        state.update(status="RUNNING", instance=_instance, total=len(pictures), stopped=None,
                     started_at=state.get("started_at") or datetime.now(timezone.utc).isoformat())
        await save_state(storage, state)
        todo = sorted(card_id for card_id in pictures if card_id not in state["copied"])
        interval, last = 1.0 / RATE_PER_SECOND, 0.0
        workers = asyncio.Semaphore(STORE_WORKERS)
        pending: set[asyncio.Task] = set()
        progress = {"since_save": 0, "reserved": 0}

        async def store(card_id, data):
            try:
                webp = await asyncio.to_thread(catalogue_webp, data)
                if state["stored_bytes"] + progress["reserved"] + len(webp) > MAX_STORED_BYTES:
                    state["stopped"] = "SIZE_GUARD"
                    return
                progress["reserved"] += len(webp)
                try:
                    stored = await asyncio.to_thread(storage.put_verified_media, webp)
                finally:
                    progress["reserved"] -= len(webp)
                state["copied"][card_id] = {"key": stored["key"], "size_bytes": int(stored["size_bytes"])}
                state["stored_bytes"] += int(stored["size_bytes"])
                state["failed"].pop(card_id, None)
            except Exception as exc:  # one bad picture must not stop the copy
                state["failed"][card_id] = type(exc).__name__ + ": " + str(exc)[:120]
                state["last_error"] = state["failed"][card_id]
            finally:
                workers.release()
                progress["since_save"] += 1
                if progress["since_save"] >= SAVE_EVERY:
                    progress["since_save"] = 0
                    await save_state(storage, state)

        try:
            for card_id in todo:
                if state.get("stopped") or state["stored_bytes"] >= MAX_STORED_BYTES:
                    state["stopped"] = state.get("stopped") or "SIZE_GUARD"
                    break
                wait = last + interval - clock()
                if wait > 0:
                    await sleep(wait)
                last = clock()
                url = pictures[card_id]
                try:
                    picture = await client.get(url)
                    check_picture(url, picture.status_code, picture.headers.get("content-type", ""),
                                  picture.content)
                except CopyStopped:
                    raise
                except Exception as exc:
                    state["failed"][card_id] = type(exc).__name__ + ": " + str(exc)[:120]
                    state["last_error"] = state["failed"][card_id]
                    continue
                await workers.acquire()
                task = asyncio.create_task(store(card_id, picture.content))
                pending.add(task)
                task.add_done_callback(pending.discard)
        finally:
            if pending:
                await asyncio.gather(*list(pending), return_exceptions=True)
        state["status"] = "STOPPED" if state.get("stopped") else "COMPLETE"
        state["finished_at"] = datetime.now(timezone.utc).isoformat()
        await save_state(storage, state)
        return state
    except CopyStopped as exc:
        state.update(status="STOPPED", stopped=str(exc), last_error=str(exc))
        await save_state(storage, state)
        return state
    finally:
        if owned:
            await client.aclose()


def _start(storage) -> None:
    global _task

    async def run():
        try:
            await run_copy(storage)
        except Exception as exc:  # status route reports it; next worker tick resumes
            log.error("YUGIOH_PICTURE_COPY_FAILED %s", type(exc).__name__)
            try:
                state = await read_state(storage)
                state.update(status="INTERRUPTED", last_error=type(exc).__name__)
                await save_state(storage, state)
            except Exception:
                pass

    _task = asyncio.create_task(run())


def _since(state: dict, key: str, now: datetime) -> timedelta | None:
    try:
        return now - datetime.fromisoformat(state.get(key) or "")
    except (TypeError, ValueError):
        return None


def auto_start_reason(state: dict, now: datetime) -> str | None:
    """Why automatic mode would start a run now, or None. Pure; reads the progress record only."""
    status = state.get("status")
    if status == "NEVER_RUN":
        return "FIRST_RUN"
    if status == "COMPLETE":
        # No finish time on the record (an older run): look again now.
        waited = _since(state, "finished_at", now)
        return "WEEKLY_RECHECK" if waited is None or waited >= AUTO_RECHECK else None
    if status == "STOPPED":
        if state.get("stopped") == "SIZE_GUARD":
            return None   # the storage ceiling is a person's decision
        waited = _since(state, "saved_at", now)
        return "RETRY_AFTER_STOP" if waited is None or waited >= AUTO_RETRY else None
    return None


async def resume_if_due() -> bool:
    """Called by the five-minute catalogue worker.

    Always: restart an unfinished run after a restart. In automatic mode also
    start the first run, retry a stopped run and re-check a finished one.
    """
    if _task is not None and not _task.done():
        return False
    from .object_storage import configured_object_storage
    storage = configured_object_storage()
    if storage is None:
        return False
    state = await read_state(storage)
    now = datetime.now(timezone.utc)
    if _lease_held_elsewhere(state, now):
        return False
    if state.get("status") in ("RUNNING", "INTERRUPTED"):
        if state.get("status") == "INTERRUPTED" and state.get("started_by") == "AUTO":
            # An automatic run that keeps failing waits an hour between tries.
            waited = _since(state, "saved_at", now)
            if waited is not None and waited < AUTO_RETRY:
                return False
        log.warning("YUGIOH_PICTURE_COPY_RESUMED copied=%s", len(state["copied"]))
        _start(storage)
        return True
    if not auto_enabled():
        return False
    reason = auto_start_reason(state, now)
    if reason is None:
        return False
    from .database_capacity import operator_bulk_hold_requested
    if operator_bulk_hold_requested():
        return False
    # Claimed in storage before the task starts, as the founder route does,
    # so a second instance sees the lease.
    state.update(status="RUNNING", instance=_instance, stopped=None, started_by="AUTO",
                 auto_reason=reason)
    await save_state(storage, state)
    log.warning("YUGIOH_PICTURE_COPY_AUTO_STARTED reason=%s copied=%s", reason, len(state["copied"]))
    _start(storage)
    return True


# ------------------------------------------------------------------ display

_display = {"loaded_at": None, "keys": {}, "read_ok": False}


async def _display_keys(storage) -> dict:
    """{catalogue provider_id: storage key} of the pictures we hold, re-read every five minutes."""
    loaded = _display["loaded_at"]
    if loaded is None or time.monotonic() - loaded > DISPLAY_REFRESH_SECONDS:
        _display["loaded_at"] = time.monotonic()
        try:
            raw_printings = await asyncio.to_thread(storage.read_job_state, PRINTINGS)
            raw_state = await asyncio.to_thread(storage.read_job_state, STATE)
            printings = json.loads(raw_printings) if raw_printings else {}
            copied = (json.loads(raw_state) or {}).get("copied", {}) if raw_state else {}
            _display["keys"] = {provider_id: copied[card_id]["key"]
                                for provider_id, card_id in printings.items() if card_id in copied}
            _display["read_ok"] = True
        except Exception as exc:  # pictures are optional; the page still loads
            _display["read_ok"] = False
            log.warning("YUGIOH_PICTURES_DISPLAY_UNAVAILABLE %s", type(exc).__name__)
    return _display["keys"]


async def pictured_printings() -> frozenset | None:
    """Catalogue provider_ids the catalogue view shows a picture for, or None if unknown.

    The same record ``attach_pictures`` shows from; for the coverage receipt.
    """
    from .object_storage import configured_object_storage
    storage = configured_object_storage()
    if storage is None:
        return None
    keys = await _display_keys(storage)
    return frozenset(keys) if _display.get("read_ok") else None


async def attach_pictures(items) -> None:
    """Fill a signed link to our copy for Yu-Gi-Oh! rows of one catalogue page."""
    rows = [row for row in items if row.get("system_code") == "YUGIOH" and row.get("provider") == "ygoprodeck"
            and not row.get("image_url")]
    if not rows:
        return
    from .object_storage import configured_object_storage
    storage = configured_object_storage()
    if storage is None:
        return
    keys = await _display_keys(storage)

    def sign_page():
        # One thread hop for the whole page (19 Dec 2026), not one per card. Signing is local arithmetic.
        for row in rows:
            key = keys.get(row.get("provider_id"))
            if not key:
                continue
            try:
                url = storage.signed_media_url(key)
            except Exception:
                continue
            row["r2_image_url"] = url
            row["image_source"] = "YGOPRODECK_COPY"
    await asyncio.to_thread(sign_page)


# ------------------------------------------------------------------- routes

router = APIRouter(prefix="/api/v1/founder/catalogue/yugioh-pictures", tags=["yugioh-pictures"])


class CopyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dry_run: bool = True
    confirm: str | None = Field(default=None, max_length=64)


async def _founder(request, user) -> None:
    from .access_control import require_business_founder
    from .db import user_connection
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id,
                               readonly_snapshot=True) as connection:
        await require_business_founder(connection)


def _summary(state: dict) -> dict:
    return {"status": state.get("status"), "copied": len(state.get("copied", {})),
            "total": state.get("total"), "stored_bytes": state.get("stored_bytes", 0),
            "stored_gb": round(state.get("stored_bytes", 0) / 1e9, 3), "max_gb": MAX_STORED_BYTES / 1e9,
            "failed": len(state.get("failed", {})), "last_error": state.get("last_error"),
            "stopped": state.get("stopped"), "started_at": state.get("started_at"),
            "saved_at": state.get("saved_at"), "finished_at": state.get("finished_at"),
            "running_here": bool(_task is not None and not _task.done()),
            "started_by": state.get("started_by"), "automatic": auto_enabled(),
            "automatic_would_start": (auto_start_reason(state, datetime.now(timezone.utc))
                                      if auto_enabled() else None)}


@router.post("/copy")
async def copy(payload: CopyRequest, request: Request,
               user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Founder only. Dry run by default; apply needs dry_run false and the confirm word."""
    await _founder(request, user)
    if not payload.dry_run and payload.confirm != CONFIRM_WORD:
        raise HTTPException(422, f'To apply, send dry_run false and confirm "{CONFIRM_WORD}".')
    storage = _storage()
    state = await read_state(storage)
    if payload.dry_run:
        import httpx
        async with httpx.AsyncClient(timeout=60, follow_redirects=False,
                                     headers={"User-Agent": USER_AGENT}) as client:
            response = await client.get(CARDINFO_URL)
        if response.status_code != 200:
            raise HTTPException(502, f"YGOPRODeck card list returned HTTP {response.status_code}")
        pictures = pictures_from_cardinfo(response.json())
        todo = sum(card_id not in state["copied"] for card_id in pictures)
        return {"mode": "DRY_RUN", "pictures_total": len(pictures), "already_copied": len(state["copied"]),
                "to_copy": todo, "estimated_gb": round((state["stored_bytes"] + todo * ESTIMATED_PICTURE_BYTES) / 1e9, 2),
                "max_gb": MAX_STORED_BYTES / 1e9, "rate_per_second": RATE_PER_SECOND,
                "picture_requests": 0, "writes": 0}
    if _task is not None and not _task.done():
        raise HTTPException(409, "The copy is already running")
    if _lease_held_elsewhere(state, datetime.now(timezone.utc)):
        raise HTTPException(409, "The copy is already running on another instance")
    if state.get("status") == "COMPLETE":
        return {"mode": "APPLY", "started": False, **_summary(state)}
    state.update(status="RUNNING", instance=_instance, stopped=None, started_by="FOUNDER")
    await save_state(storage, state)
    _start(storage)
    return {"mode": "APPLY", "started": True, **_summary(state)}


@router.get("/status")
async def status(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Founder only. Copied / total / bytes / last error, from the stored progress record."""
    await _founder(request, user)
    return _summary(await read_state(_storage()))
