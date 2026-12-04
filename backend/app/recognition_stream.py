"""The scan's answer as it becomes known (package 24-D part 3).

``POST /api/v1/recognition/resolve-stream`` runs exactly the scan that
``POST /api/v1/recognition/resolve`` runs (the same ``_recognize_card``) and
sends newline-delimited JSON as each stage is reached:

    {"event":"reading", ...}      what was read from the photo
    {"event":"suggestion", ...}   the first candidate, to show at once
    {"event":"final", ...}        the run: exactly the /resolve response

``suggestion`` is sent as soon as the candidates are resolved. Storing the
candidates and the run, keeping the photo, and the wait for the outside helper
all happen after it, so none of them delays what the seller sees.

It is display only. A suggestion is marked as still being checked, carries no
score or decision, and nothing can be selected, priced or added from it; the
decision is the ``final`` event's, made by the same rules as ever.

Failures:

* before anything was sent: the same HTTP status and message as ``/resolve``
  (busy 429 with Retry-After, 409, 422 ...);
* after ``reading`` or ``suggestion``: a ``final`` event with ``ok: false``
  and a plain reason. Nothing is half-shown as a result;
* the scan outlasts the limit ``/resolve`` has (55 s): 504 with the same
  message before anything was sent, a failed ``final`` after;
* the connection is cut: the scan carries on and stores its run. Sending the
  same photo again (either endpoint) returns that stored run through the
  scan's idempotency key; while it is still running the answer is the
  existing 409, and the scanner waits and asks again.
"""
from __future__ import annotations

import asyncio
import json
import logging
from contextlib import AsyncExitStack
from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse

from . import recognition
from .auth import AuthenticatedUser, require_user
from .request_deadlines import REQUEST_TOO_SLOW, request_deadline_seconds

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/recognition", tags=["recognition"])

MEDIA_TYPE = "application/x-ndjson"
FAILED_AFTER_START = ("We could not finish checking this photo. Nothing was added. "
                      "Retry this photo.")
# The scan has the same overall limit as /resolve (request_deadlines.py). The
# middleware's own limit ends when the first line is sent, so it is applied
# here to the whole scan: a lost scan answers and frees its reading slot.
SCAN_DEADLINE_SECONDS = request_deadline_seconds("POST", "/api/v1/recognition/resolve") or 55.0
_deadline = asyncio.timeout            # named so a test can end a scan's time by hand
# Scans whose connection may have gone: kept referenced so they finish.
_RUNNING: set[asyncio.Task] = set()


def _text(value: Any, limit: int = 300) -> str:
    return str(value or "").strip()[:limit]


def reading_event(observation: Any) -> dict[str, Any]:
    """What was read, in the few fields the strip can show. No long text."""
    return {
        "event": "reading",
        "object_type": observation.object_type,
        "game": observation.game,
        "language": observation.language,
        "name": _text(observation.name_guess),
        "name_english": _text(observation.name_english_guess),
        "card_number": _text(observation.card_number, 80),
        "set_code": _text(observation.set_code, 80),
    }


def suggestion_event(candidates: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The first candidate the result will list (hard-rejected ones are never
    shown), in the shape of the scanner's provisional guess. None when there
    is nothing to suggest."""
    ordered = sorted(candidates or [], key=recognition.candidate_display_order)
    first = next((item for item in ordered if not item.get("hard_rejected")), None)
    if first is None:
        return None
    snapshot = first.get("candidate_snapshot") or {}
    name = _text(snapshot.get("name"))
    number = _text(snapshot.get("card_number") or snapshot.get("base_card_id"), 80)
    if not (name or number):
        return None
    picture = next((url for url in (_text(snapshot.get(key), 2000) for key in
                                    ("display_image_url", "image_url", "reference_image_url"))
                    if url.lower().startswith("https://")), None)
    return {
        "event": "suggestion",
        # Read by scanner-instant.js exactly like an instant guess: shown as
        # "Looks like ... · checking…", never selected.
        "quick_match": {
            "state": "QUICK_MATCH_CHECKING", "confirmed": False, "source": "READING",
            "catalogue_id": str(first["catalogue_id"]) if first.get("catalogue_id") else None,
            "system_code": first.get("system_code"),
            "reference": {"provider": first.get("provider"), "provider_id": first.get("provider_id")},
            "image_url": picture,
            "candidate_snapshot": {"name": name, "card_number": number, "game": snapshot.get("game"),
                                   "set_name": _text(snapshot.get("set_name")),
                                   "language": first.get("provider_language") or snapshot.get("language")},
        },
    }


def _line(event: dict[str, Any]) -> bytes:
    return (json.dumps(event, default=str, separators=(",", ":")) + "\n").encode()


def _final(result: dict[str, Any]) -> dict[str, Any]:
    run = result.get("run") if isinstance(result, dict) else None
    return {"event": "final", "ok": True, "run_id": (run or {}).get("id"), "result": result}


@router.post("/resolve-stream")
async def recognize_card_stream(
    payload: recognition.RecognitionRequest,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> StreamingResponse:
    settings = recognition.get_settings()
    if not getattr(settings, "recognition_resolve_stream_enabled", True):
        # The scanner then uses /resolve.
        raise HTTPException(status_code=404, detail="Not Found")
    capacity = recognition.scan_capacity(settings)
    queue: asyncio.Queue = asyncio.Queue()
    sent = {"events": 0}

    def emit(kind: str, value: Any) -> None:
        try:
            event = reading_event(value) if kind == "reading" else suggestion_event(value)
        except Exception as exc:  # noqa: BLE001 - a progress line never breaks the scan
            log.warning("RECOGNITION_STREAM_EVENT_SKIPPED kind=%s type=%s", kind, type(exc).__name__)
            return
        if event is not None:
            sent["events"] += 1
            queue.put_nowait(event)

    async def work() -> None:
        kept: dict[str, Any] = {}
        result = None
        try:
            try:
                async with recognition.user_scan_slot(user.user_id, capacity["per_user_max_in_flight"]):
                    with recognition.reference_download_budget(
                        getattr(settings, "recognition_reference_downloads_per_scan", 24)
                    ) as downloads:
                        async with AsyncExitStack() as stack, _deadline(SCAN_DEADLINE_SECONDS):
                            result = await recognition._recognize_card(
                                payload, request, user, downloads, capacity, stack, kept=kept, _events=emit)
            except recognition.ScanSlotsFull:
                # The same answer as /resolve: nothing was read, stored or charged.
                raise HTTPException(
                    status_code=429,
                    detail="Too many scans are being read at once. This one will start in a moment.",
                    headers={"Retry-After": "2"},
                ) from None
        except BaseException as exc:  # noqa: BLE001 - reported to the seller below
            if isinstance(exc, asyncio.CancelledError):
                raise
            if sent["events"] == 0:
                queue.put_nowait(exc)           # nothing shown yet: a plain HTTP error
            else:
                detail = (exc.detail if isinstance(exc, HTTPException) and isinstance(exc.detail, str)
                          else REQUEST_TOO_SLOW if isinstance(exc, TimeoutError) else None)
                log.error("RECOGNITION_STREAM_FAILED_AFTER_START type=%s", type(exc).__name__)
                queue.put_nowait({"event": "final", "ok": False, "run_id": str(kept["run_id"]) if kept.get("run_id") else None,
                                  "reason": detail or FAILED_AFTER_START, "retry": True})
        else:
            sent["events"] += 1
            queue.put_nowait(_final(result))
        finally:
            queue.put_nowait(None)
        if result is not None:
            # After the answer, as /resolve does: keep the photo, record the
            # on-phone photo checks. Neither can fail the scan.
            try:
                after = BackgroundTasks()
                recognition.schedule_scan_photo_keep(after, request, user, kept, result)
                recognition.schedule_capture_quality(after, request, user, kept, payload.capture_quality)
                await after()
            except Exception as exc:  # noqa: BLE001
                log.warning("RECOGNITION_STREAM_AFTER_FAILED type=%s", type(exc).__name__)

    task = asyncio.get_running_loop().create_task(work())
    _RUNNING.add(task)
    task.add_done_callback(_RUNNING.discard)

    first = await queue.get()
    if isinstance(first, BaseException):
        raise first

    async def lines():
        event = first
        while event is not None:
            if isinstance(event, BaseException):   # cannot happen after an event; be safe
                yield _line({"event": "final", "ok": False, "run_id": None, "reason": FAILED_AFTER_START, "retry": True})
                return
            yield _line(event)
            event = await queue.get()

    return StreamingResponse(lines(), media_type=MEDIA_TYPE,
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
