"""Keep the live pre-read frames of founder and test-account scans (scan bench, 8 Dec 2026).

While a founder or listed test account frames a card, the scanner sends the
number strip to ``/api/v1/recognition/pre-read`` a few times a second
(live_pre_read.py; that route already refuses every other account). Until now
the strips were read and dropped. For the scan bench they are now kept with the
scan they led to:

* **Remember:** each strip the pre-read route accepted is held briefly in this
  process (per user, at most ``BUFFER_MAX`` strips from the last
  ``BUFFER_SECONDS``), with the pre-read's own answer for it.
* **Keep:** when that user's scan photo is kept (recognition_scan_photos.py),
  the held strips are taken, scored for sharpness, and the sharpest
  ``SCAN_FRAMES_PER_SCAN`` (5) go to the private object store under
  ``<prefix>/scan-frames/<owner>/<run>/<n>.jpg`` with one row each in
  ``tcg.recognition_scan_frames``. Best effort, after the answer is sent; a
  failure logs a code only.
* **Retention:** a frame goes with its scan photo. When the photo is marked
  deleted, the hourly cleanup removes the frames' objects too.
* **Never public:** never signed, never on a listing; nothing logs a frame, its
  key or a link.

The capture measures and lens class are already kept on every scan
(``recognition_runs.provider_evidence.capture_quality``), so nothing more is
stored for them here.

Strips are held in this process only. If the strips and the scan reach
different server processes, that scan simply keeps no frames.

Switch: ``TCG_SCAN_FRAME_KEEP_ENABLED`` (default on).
"""
from __future__ import annotations

import asyncio
import io
import logging
import os
import time
from collections import defaultdict, deque
from typing import Any
from uuid import UUID, uuid4

from .access_control import require_platform_admin
from .db import user_connection
from .object_storage import SCAN_FRAME_MAX_BYTES, SCAN_FRAMES_PER_SCAN, ObjectStorageError, configured_object_storage

log = logging.getLogger(__name__)

KEEP_SWITCH = "TCG_SCAN_FRAME_KEEP_ENABLED"
BUFFER_SECONDS = 45.0
BUFFER_MAX = 40
UPLOAD_TIMEOUT_SECONDS = 30.0
DELETE_TIMEOUT_SECONDS = 15.0
CLEANUP_BATCH = 500

INSERT_SQL = """
insert into tcg.recognition_scan_frames(run_id,frame_index,owner_id,object_key,size_bytes,sha256,
  sharpness,seconds_before_scan,pre_read_number,pre_read_confidence)
values ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)
on conflict (run_id,frame_index) do nothing
"""
DUE_SQL = "select run_id,frame_index,object_key from tcg.recognition_scan_frames_due($1)"
REMOVED_SQL = "select tcg.recognition_scan_frame_object_removed($1,$2::smallint)"

# user id -> deque of (monotonic seconds, strip bytes, pre-read number, confidence)
_held: dict[str, deque] = defaultdict(lambda: deque(maxlen=BUFFER_MAX))


def keep_enabled() -> bool:
    return os.getenv(KEEP_SWITCH, "true").strip().lower() not in {"false", "0", "no", "off"}


def _prune(window: deque, now: float) -> None:
    while window and now - window[0][0] > BUFFER_SECONDS:
        window.popleft()


def remember(user_id: Any, data: bytes, answer: Any, *, now: float | None = None) -> None:
    """Hold one accepted pre-read strip for the user's next scan. Never raises."""
    try:
        if not keep_enabled() or not isinstance(data, bytes) or not 0 < len(data) <= SCAN_FRAME_MAX_BYTES:
            return
        now = time.monotonic() if now is None else now
        answer = answer if isinstance(answer, dict) else {}
        number = answer.get("number")
        confidence = answer.get("confidence")
        window = _held[str(user_id)]
        _prune(window, now)
        window.append((now, data, str(number)[:40] if number else None,
                       float(confidence) if isinstance(confidence, (int, float)) else None))
    except Exception as exc:  # noqa: BLE001 - the pre-read answer never depends on this
        log.warning("SCAN_FRAME_REMEMBER_FAILED type=%s", type(exc).__name__)


def take(user_id: Any, *, now: float | None = None) -> list[tuple[float, bytes, str | None, float | None]]:
    """The user's held strips from the last BUFFER_SECONDS, oldest first; the hold is emptied."""
    now = time.monotonic() if now is None else now
    window = _held.pop(str(user_id), None)
    if not window:
        return []
    _prune(window, now)
    return [(now - at, data, number, confidence) for at, data, number, confidence in window]


def sharpness(data: bytes) -> float:
    """Edge energy of the strip (variance of a Laplacian on greyscale). 0 when it cannot be read."""
    try:
        from PIL import Image, ImageFilter, ImageStat  # noqa: PLC0415

        with Image.open(io.BytesIO(data)) as image:
            grey = image.convert("L")
            if grey.width > 800:
                grey = grey.resize((800, max(1, round(grey.height * 800 / grey.width))))
            edges = grey.filter(ImageFilter.Kernel((3, 3), (0, 1, 0, 1, -4, 1, 0, 1, 0), scale=1, offset=128))
            return round(float(ImageStat.Stat(edges).var[0]), 3)
    except Exception:  # noqa: BLE001 - an unreadable strip is simply not chosen
        return 0.0


def pick(held: list[tuple[float, bytes, str | None, float | None]]) -> list[dict[str, Any]]:
    """The sharpest SCAN_FRAMES_PER_SCAN strips (ties: nearer the scan first), sharpest first."""
    scored = [{"seconds_before_scan": round(min(max(ago, 0.0), 120.0), 3), "data": data, "number": number,
               "confidence": confidence if confidence is None or 0 <= confidence <= 1 else None,
               "sharpness": sharpness(data)} for ago, data, number, confidence in held]
    scored = [item for item in scored if item["sharpness"] > 0]
    scored.sort(key=lambda item: (-item["sharpness"], item["seconds_before_scan"]))
    return scored[:SCAN_FRAMES_PER_SCAN]


def _storage() -> Any | None:
    try:
        return configured_object_storage()
    except ObjectStorageError:
        return None


async def keep_frames(pool: Any, user_id: Any, request_id: str, *, owner_id: Any, run_id: Any,
                      held: list[tuple[float, bytes, str | None, float | None]], storage: Any = None) -> str:
    """Store the sharpest held strips of one kept scan privately. Never raises; returns a short code."""
    try:
        storage = storage if storage is not None else _storage()
        if storage is None:
            return "STORAGE_OFF"
        chosen = await asyncio.to_thread(pick, held)
        if not chosen:
            return "NO_FRAMES"
        kept = 0
        for index, frame in enumerate(chosen):
            try:
                stored = await asyncio.wait_for(
                    asyncio.to_thread(storage.put_scan_frame, frame["data"], owner_id=owner_id, run_id=run_id,
                                      index=index), UPLOAD_TIMEOUT_SECONDS)
            except Exception as exc:  # noqa: BLE001
                log.warning("SCAN_FRAME_KEEP_FAILED code=UPLOAD_%s run_id=%s", type(exc).__name__, run_id)
                continue
            try:
                async with user_connection(pool, user_id, request_id) as connection:
                    await connection.execute(INSERT_SQL, run_id, index, owner_id, stored["key"],
                                             int(stored["size_bytes"]), stored["sha256"], frame["sharpness"],
                                             frame["seconds_before_scan"], frame["number"], frame["confidence"])
                kept += 1
            except Exception as exc:  # noqa: BLE001
                log.warning("SCAN_FRAME_KEEP_FAILED code=RECORD_%s run_id=%s", type(exc).__name__, run_id)
                # An object with no row would never be cleaned up: remove it now.
                try:
                    await asyncio.wait_for(asyncio.to_thread(storage.delete_scan_frame, stored["key"]),
                                           DELETE_TIMEOUT_SECONDS)
                except Exception as remove_exc:  # noqa: BLE001
                    log.warning("SCAN_FRAME_ORPHAN_REMOVE_FAILED run_id=%s type=%s", run_id,
                                type(remove_exc).__name__)
        return f"KEPT_{kept}"
    except Exception as exc:  # noqa: BLE001 - never let keeping frames break anything
        log.warning("SCAN_FRAME_KEEP_FAILED code=UNEXPECTED_%s run_id=%s", type(exc).__name__, run_id)
        return "FAILED"


def schedule_keep(background_tasks: Any, request: Any, user: Any, kept: dict[str, Any], result: Any) -> None:
    """After a kept scan photo, queue that user's held strips to be kept with it. Never raises.

    The strips are taken now (not in the background task), so the user's next scan never gets them.
    Runs after the photo's own task, so the photo row the frames belong to exists first.
    """
    try:
        from .recognition_scan_photos import keep_enabled as photo_keep_enabled, keep_wanted  # noqa: PLC0415

        if background_tasks is None or not kept or not kept.get("run_id"):
            return
        held = take(user.user_id)
        if not held or not keep_enabled() or not photo_keep_enabled() or not keep_wanted(result):
            return
        background_tasks.add_task(
            keep_frames, request.app.state.db_pool, user.user_id, str(request.state.request_id),
            owner_id=kept["owner_id"], run_id=kept["run_id"], held=held)
    except Exception as exc:  # noqa: BLE001
        log.warning("SCAN_FRAME_KEEP_FAILED code=SCHEDULE_%s", type(exc).__name__)


async def cleanup_scan_frames(pool: Any, actor_user_id: Any, *, storage: Any = None,
                              limit: int = CLEANUP_BATCH) -> dict[str, int | str]:
    """Remove the frames of scan photos the photo cleanup has marked deleted. Runs as a platform admin."""
    counts: dict[str, int | str] = {"frames_due": 0, "frames_removed": 0, "frames_failed": 0}
    storage = storage if storage is not None else _storage()
    if storage is None:
        return {**counts, "skipped": "STORAGE_OFF"}
    actor = UUID(str(actor_user_id))
    request_id = f"scan-frame-cleanup:{uuid4()}"
    async with user_connection(pool, actor, request_id) as connection:
        await require_platform_admin(connection)
        due = list(await connection.fetch(DUE_SQL, limit))
    counts["frames_due"] = len(due)
    for row in due:
        try:
            await asyncio.wait_for(asyncio.to_thread(storage.delete_scan_frame, row["object_key"]),
                                   DELETE_TIMEOUT_SECONDS)
            async with user_connection(pool, actor, request_id) as connection:
                await require_platform_admin(connection)
                await connection.fetchval(REMOVED_SQL, row["run_id"], row["frame_index"])
            counts["frames_removed"] += 1
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - retried on the next run
            counts["frames_failed"] += 1
            log.error("SCAN_FRAME_CLEANUP_FAILED run_id=%s type=%s", row["run_id"], type(exc).__name__)
    return counts
