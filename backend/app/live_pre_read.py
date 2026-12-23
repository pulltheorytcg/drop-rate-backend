"""Live pre-read of the collector number (Plan 25, architecture decision 5 Dec 2026, step c).

While the seller frames a card, the scanner sends the number strip it cuts
from the camera picture a few times a second. This route has the internal OCR
reader read it, holds the read to the real set codes, and snaps it to a valid
number in the same set. The scanner accepts a number only when three frames
agree, then turns the guide green and shows it.

Founder accounts only (platform admin), behind TCG_LIVE_PRE_READ_ENABLED, which
is off by default. Nothing is added to stock: the number is only shown. Since
8 Dec 2026 the accepted strips are held briefly so the sharpest few can be kept
privately with the scan they led to, for the scan bench
(recognition_scan_frames.py, TCG_SCAN_FRAME_KEEP_ENABLED). A busy or failing reader answers "no number" and the scanner
carries on as before.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import logging
import time
from collections import defaultdict, deque
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from .ownership import current_owner
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .free_number_reader import _candidates, _prefixes, restricted_numbers, silence_cause, snap_number
from .settings import get_settings

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/recognition", tags=["recognition"])

MAX_STRIP_BYTES = 400_000
PER_USER_PER_SECOND = 4
READ_TIMEOUT_SECONDS = 3.0
_recent: dict[str, deque] = defaultdict(deque)


class PreReadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    strip: str = Field(min_length=32, max_length=600_000)   # data:image/jpeg;base64,...


def enabled(settings: Any = None) -> bool:
    settings = settings or get_settings()
    return bool(getattr(settings, "live_pre_read_enabled", False) and getattr(settings, "ocr_reader_url", None)
                and getattr(settings, "ocr_reader_secret", None))


def allow(user_key: str, now: float | None = None) -> bool:
    """At most PER_USER_PER_SECOND reads a second per user (in this process)."""
    now = time.monotonic() if now is None else now
    window = _recent[user_key]
    while window and now - window[0] >= 1.0:
        window.popleft()
    if len(window) >= PER_USER_PER_SECOND:
        return False
    window.append(now)
    return True


def number_confidence(lines: list[str], scores: list[Any], prefixes: Any) -> float | None:
    """The OCR engine's lowest confidence over the lines that gave a number read (6 Dec 2026).

    None when the reader sent no scores (an older reader) or no single line held a number:
    the scanner then treats the read as not exact, so it needs 3 agreeing reads, never 2.
    """
    if not scores or len(scores) != len(lines):
        return None
    found = []
    for line, score in zip(lines, scores):
        if restricted_numbers(line, prefixes):
            try:
                found.append(float(score))
            except (TypeError, ValueError):
                return None
    return round(min(found), 3) if found else None


async def pre_read_allowed(connection: Any, settings: Any = None) -> bool:
    """Founder accounts, and owners listed in TCG_LIVE_PRE_READ_OWNER_IDS (6 Dec 2026).

    The owner tests on a seller account; listing its owner id gives it the live pre-read.
    Every other seller is unchanged. False on any error. With TCG_PILOTS_LIST_ONLY on (Plan 32 step 2),
    founders are no longer automatic: listed accounts only.
    """
    from .pilot_access import founders_automatic  # noqa: PLC0415

    settings = settings or get_settings()
    try:
        if founders_automatic(settings) and await connection.fetchval("select tcg.is_platform_admin()"):
            return True
        listed = {str(owner_id).lower() for owner_id in (getattr(settings, "live_pre_read_owner_ids", ()) or ())}
        if not listed:
            return False
        owner = await current_owner(connection)
        return str(owner["id"]).lower() in listed
    except Exception:  # noqa: BLE001 - no membership, or the database is busy: not allowed
        return False


def strip_bytes(value: str) -> bytes:
    head, _, body = value.partition(",")
    if not head.startswith("data:image/jpeg;base64") or not body:
        raise ValueError("BAD_STRIP")
    try:
        data = base64.b64decode(body, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("BAD_STRIP") from exc
    if not data or len(data) > MAX_STRIP_BYTES:
        raise ValueError("BAD_STRIP")
    return data


async def _read_strip(data: bytes, settings: Any) -> dict[str, Any]:
    import httpx  # noqa: PLC0415
    # 7 Dec 2026: the pre-read lane, so frames never queue behind whole-photo scan reads (and vice versa).
    body = {"image_b64": base64.b64encode(data).decode("ascii"), "cuts": [{"name": "photo"}], "lane": "pre_read"}
    async with httpx.AsyncClient(timeout=READ_TIMEOUT_SECONDS) as client:
        response = await client.post(str(settings.ocr_reader_url).rstrip("/") + "/v1/read", json=body,
                                     headers={"X-OCR-Reader-Key": str(settings.ocr_reader_secret)})
    if response.status_code != 200:
        raise RuntimeError(f"READER_HTTP_{response.status_code}")
    return response.json()


@router.post("/pre-read")
async def recognition_pre_read(
    payload: PreReadRequest,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    """One strip frame: the snapped valid number, or none. Founder and listed test accounts only."""
    settings = get_settings()
    if not enabled(settings):
        raise HTTPException(status_code=404, detail="Live number reading is not switched on")
    try:
        data = strip_bytes(payload.strip)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="The number strip could not be read") from exc
    if not allow(str(user.user_id)):
        return {"number": None, "reads": [], "busy": True}
    began = time.perf_counter()
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        if not await pre_read_allowed(connection, settings):
            raise HTTPException(status_code=403, detail="Live number reading is for founder and listed test accounts")
        try:
            reply = await asyncio.wait_for(_read_strip(data, settings), READ_TIMEOUT_SECONDS + 0.5)
        except Exception as exc:  # noqa: BLE001 - the scanner simply carries on
            log.warning("LIVE_PRE_READ_FAILED code=%s", type(exc).__name__ if not isinstance(exc, RuntimeError)
                        else str(exc)[:40])
            return {"number": None, "reads": [], "busy": False}
        answer = await judge_frame(connection, reply)
    # 8 Dec 2026 (scan bench): held for this account's next kept scan (recognition_scan_frames.py).
    from .recognition_scan_frames import remember  # noqa: PLC0415
    remember(user.user_id, data, answer)
    return {**answer, "ms": round((time.perf_counter() - began) * 1000, 1)}


async def judge_frame(connection: Any, reply: dict[str, Any]) -> dict[str, Any]:
    """The reader's reply for one strip frame as the scanner gets it: the snapped valid number, the reads,
    the snap distance, the confidence and why there is no number (also used by the live-speed check)."""
    photo = (reply.get("reads") or {}).get("photo") or {}
    text = " | ".join(photo.get("lines") or [])
    prefixes = await _prefixes(connection)
    reads = restricted_numbers(text, prefixes)
    confidence = number_confidence(list(photo.get("lines") or []), list(photo.get("scores") or []), prefixes)
    candidates = await _candidates(connection, reads) if reads else {}
    snapped, distance = snap_number(reads, candidates) if candidates else (None, None)
    # Step (g): why no number yet, for the scanner's coaching line (the name is not needed here).
    return {"number": snapped, "reads": reads[:3], "snap_distance": distance, "confidence": confidence,
            "cause": silence_cause(text, reads, snapped, True), "ms_ocr": photo.get("ms"),
            "ms_reader_wait": reply.get("lane_wait_ms")}
