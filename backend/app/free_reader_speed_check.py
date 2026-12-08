"""Live-speed check of the free reader against the real reader service (7 Dec 2026).

Sunny's phone test of 7 Dec: the replay said the free reader was ready, but live, 32 of 33 free reads
timed out. The replay reads one photo at a time, in-process; the live service took several scans in
flight plus the pre-read frames. This check is a permanent switch-on condition: about 30 stored scans
sent through the API's own free-read code and the real reader at a seller's pace (one every 9 s), with
the pre-read frames the phone sends while it frames each card.

Two passes over the same photos:
  - calm: one scan at a time, nothing else in flight (what the replay measures);
  - paced: one scan every PACE_S seconds, each preceded by FRAMES_PER_SCAN pre-read frames.
Pass (lead's decision, 7 Dec: what the seller experiences; the free answer only has to be ready before
the paid one, about 20 s):
  (a) paced whole free-read p95 <= FREE_READ_P95_LIMIT_MS (6 s), reported beside the paid read's p50;
  (b) pre-read frame p95 <= FRAME_P95_LIMIT_MS (1 s), since the lock needs fast frames;
  (c) no reader errors and no busy refusals, on scan reads or frames;
  (d) on every scan the paced answer equals the calm answer (same accept, same number), so right-first
      matches the replay for the branches that are on.
Whole-read and OCR-only times are both reported. The lock (the phone's vote: the same snapped number on
PRE_READ_AGREE of the last PRE_READ_WINDOW frames, or PRE_READ_AGREE_EXACT exact confident ones) is
worked out per scan from its frames. The frames are cut from the stored photo with a small shift and
size change each, so they are steadier than a hand-held camera: the lock rate is an upper bound.

Read only toward data: nothing is inserted anywhere but one private job-state record (the last result).
No recognition run is created, so nothing counts as anyone's scan. The photos and answers are read
through the audited platform-admin functions, by a platform admin.

A watch loop (TCG_FREE_READER_WATCH_ENABLED, default off) every WATCH_EVERY_S seconds:
  - raises a founder Action Required item when READER_ERROR is over ALERT_SHARE of scans in the last
    ALERT_WINDOW_S seconds (at least ALERT_MIN_SCANS scans), and resolves it when it is back under;
  - runs this check when the API's or the reader's deployment changed since the last result, and no
    real scan arrived in the last QUIET_S seconds (never on top of a seller's scanning).

Founder routes: GET  /api/v1/founder/recognition/free-reader-speed-check   (the last result)
                POST /api/v1/founder/recognition/free-reader-speed-check   (run now, in the background)
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import math
import os
import re
import time
from datetime import datetime, timedelta, timezone
from collections import Counter
from typing import Annotated, Any, Awaitable, Callable, Mapping, Sequence
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request

from .access_control import require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .settings import get_settings

log = logging.getLogger(__name__)

SCANS = 30
PACE_S = 9.0
FRAMES_PER_SCAN = 8
FRAME_GAP_S = 0.4                    # the phone sends 2 to 3 strip frames a second while framing
BREAKDOWN_KEYS = ("ms_picture", "ms_pick_fetch", "ms_pick_embed", "ms_pick_orb", "pick_cache_hits",
                  "pick_cache_misses", "ms_reader_wait", "ms_reader_work",
                  "ms_cuts")
FREE_READ_P95_LIMIT_MS = 6000.0
FRAME_P95_LIMIT_MS = 1000.0
PRE_READ_WINDOW, PRE_READ_AGREE, PRE_READ_AGREE_EXACT = 5, 3, 2     # scanner-flow.js, same numbers
PRE_READ_EXACT_MIN_CONFIDENCE = 0.90
SCAN_TIMEOUT_S = 30.0
FRAME_TIMEOUT_S = 3.5
STATE_NAME = "free-reader-speed-check"
STRIP_BAND = (0.80, 1.03)            # the reader's own number band (tools/ocr_reader STRIP)
GUIDE_FILL = 0.86
FRAME_WIDTH = 640
WATCH_EVERY_S = 600
ALERT_WINDOW_S = 600
ALERT_SHARE = 0.10
ALERT_MIN_SCANS = 5
QUIET_S = 300
ALERT_CODE = "FREE_READER_ERRORS"

PHOTOS_SQL = "select * from tcg.benchmark_kept_photos($1::uuid[])"
ANSWERS_SQL = "select * from tcg.benchmark_kept_answers($1::uuid[])"
OWN_OWNERS_SQL = "select m.owner_id from tcg.owner_memberships m where m.user_id=$1 and m.active"
ERROR_RATE_SQL = """
select count(*) filter (where provider_evidence ? 'free_reader_shadow') as scans,
       count(*) filter (where provider_evidence->'free_reader_shadow'->>'silence_cause' = 'READER_ERROR') as errors
from tcg.recognition_runs where created_at >= now() - make_interval(secs => $1)
"""
LAST_SCAN_SQL = "select max(created_at) from tcg.recognition_runs"
PAID_P50_SQL = """
select percentile_cont(0.5) within group (order by (provider_evidence->'timings_ms'->>'vision')::numeric) as p50,
       count(*) as scans
from tcg.recognition_runs
where created_at >= now() - interval '7 days' and (provider_evidence->'timings_ms'->>'vision') ~ '^[0-9.]+$'
"""

_running: dict[str, Any] = {"task": None}


# --- Pure parts ------------------------------------------------------------------------------------

def percentile(values: Sequence[float], share: float) -> float | None:
    """Nearest-rank percentile (share 0.95 -> p95); None for no values."""
    ordered = sorted(float(v) for v in values)
    if not ordered:
        return None
    return ordered[max(0, min(len(ordered) - 1, math.ceil(share * len(ordered)) - 1))]


def schedule(scans: int, pace_s: float = PACE_S, frames: int = FRAMES_PER_SCAN,
             gap_s: float = FRAME_GAP_S) -> list[tuple[float, str, int]]:
    """(seconds from start, "frame" or "scan", scan index), in time order. Each scan's frames come in the
    seconds before its shutter, so they overlap the previous scans' reads, as on a phone."""
    lead = frames * gap_s
    events = []
    for index in range(scans):
        shutter = lead + index * pace_s
        events += [(round(shutter - (frames - k) * gap_s, 3), "frame", index) for k in range(frames)]
        events.append((round(shutter, 3), "scan", index))
    return sorted(events, key=lambda e: (e[0], e[1] != "frame"))


def number_key(value: object) -> str:
    """Same loose key as the replay: case, spaces and zero padding ignored (019/064 = 19/64)."""
    text = re.sub(r"[^0-9A-Z/-]", "", str(value or "").upper())
    return re.sub(r"(?<![A-Z0-9])0+(?=\d)|(?<=[/-])0+(?=\d)", "", text)


def same_number(read: object, truth: object) -> bool:
    got, want = number_key(read), number_key(truth)
    if not got or not want:
        return False
    return got == want or ("/" not in want and "/" in got and got.split("/")[0] == want)


def answer_of(record: Mapping[str, Any] | None) -> tuple[bool, str]:
    """What the free reader would show: (accepted, the number), compared calm against paced."""
    if not record or record.get("error"):
        return False, ""
    accepted = bool(record.get("would_accept"))
    return accepted, number_key(record.get("snapped_number")) if accepted else ""


def lock_of(frames: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """The phone's vote over one card's frames, in order: the number it would lock on, if any."""
    votes: list[tuple[str | None, bool]] = []
    best = 0
    for frame in frames:
        number = frame.get("number") if not frame.get("error") else None
        exact = bool(number) and frame.get("snap_distance") == 0 and isinstance(frame.get("confidence"), (int, float)) \
            and frame["confidence"] >= PRE_READ_EXACT_MIN_CONFIDENCE
        votes = (votes + [(number, exact)])[-PRE_READ_WINDOW:]
        tally: dict[str, list] = {}
        for got, sure in votes:
            if got:
                entry = tally.setdefault(got, [0, True])
                entry[0] += 1
                entry[1] = entry[1] and sure
        best = max([best, *[count for count, _ in tally.values()]])
        agreed = next((n for n, (count, sure) in tally.items()
                       if count >= PRE_READ_AGREE or (sure and count >= PRE_READ_AGREE_EXACT)), None)
        if agreed:
            return {"locked": True, "number": agreed, "best_agree": best}
    return {"locked": False, "number": None, "best_agree": best}


def breakdown(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Where the paced free-read time went (Fable, 7 Dec 2026), p50 and p95 of each part in ms: the OCR
    read, the reference picture downloads, the picture model (DINOv2) and ORB, the whole picture step,
    and the rest (database look-ups, waits). The target for switching the paid reader off: whole p95 <= 3 s."""
    def part(values):
        values = [float(v) for v in values if v is not None]
        return {"p50": percentile(values, 0.5), "p95": percentile(values, 0.95), "scans": len(values)}
    ok = [r for r in rows if not r.get("error")]
    rest = [r["ms"] - (r.get("ms_ocr") or 0) - (r.get("ms_picture") or 0) for r in ok if r.get("ms") is not None]
    cut = lambda name: part((r.get("ms_cuts") or {}).get(name) for r in ok)  # noqa: E731
    return {"ocr": part(r.get("ms_ocr") for r in ok), "reader_queue": part(r.get("ms_reader_wait") for r in ok),
            "reader_work": part(r.get("ms_reader_work") for r in ok),
            "cut_strip": cut("strip"), "cut_name": cut("name"), "cut_lower": cut("lower"),
            "picture_downloads": part(r.get("ms_pick_fetch") for r in ok),
            "picture_model": part(r.get("ms_pick_embed") for r in ok), "orb": part(r.get("ms_pick_orb") for r in ok),
            "picture_step": part(r.get("ms_picture") for r in ok), "rest": part(rest), "target_whole_p95_ms": 3000.0}


def picture_cache(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """References scored from the feature store against those downloaded (PICK_CACHE_MISS), this run."""
    hits = sum(int(r.get("pick_cache_hits") or 0) for r in rows)
    misses = sum(int(r.get("pick_cache_misses") or 0) for r in rows)
    on = any(r.get("pick_cache_hits") is not None for r in rows)
    return {"on": on, "stored": hits, "downloaded": misses,
            "hit_rate": round(hits / (hits + misses), 3) if hits + misses else None}


def frame_reasons(frames: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """Frame-level reasons, for a lock that did not form: answered, numbered, exact, timeouts, causes."""
    out: dict[str, int] = {"frames": len(frames), "answered": 0, "numbered": 0, "exact": 0, "errors": 0, "busy": 0}
    for frame in frames:
        if frame.get("error") == "BUSY":
            out["busy"] += 1
        elif frame.get("error"):
            out["errors"] += 1
        else:
            out["answered"] += 1
            if frame.get("number"):
                out["numbered"] += 1
                out["exact"] += int(frame.get("snap_distance") == 0 and (frame.get("confidence") or 0) >= PRE_READ_EXACT_MIN_CONFIDENCE)
            elif frame.get("cause"):
                key = f"cause_{frame['cause']}"
                out[key] = out.get(key, 0) + 1
    return out


def verdict(calm: Sequence[Mapping[str, Any]], paced: Sequence[Mapping[str, Any]],
            frames: Sequence[Mapping[str, Any]], paid_p50_ms: float | None = None) -> dict[str, Any]:
    """The pass/fail line from the two passes and the pre-read frames."""
    paced_ms = [row["ms"] for row in paced if row.get("ms") is not None and not row.get("error")]
    frame_ms = [row["ms"] for row in frames if row.get("ms") is not None and not row.get("error")]
    by_index = {row["index"]: row for row in calm}
    mismatches = [row["index"] for row in paced
                  if answer_of(row) != answer_of(by_index.get(row["index"]))]
    errors = sum(1 for row in paced if row.get("error") and row.get("error") != "BUSY")
    busy = sum(1 for row in paced if row.get("error") == "BUSY")
    frame_errors = sum(1 for row in frames if row.get("error") and row.get("error") != "BUSY")
    frame_busy = sum(1 for row in frames if row.get("error") == "BUSY")
    p95 = percentile(paced_ms, 0.95)
    frame_p95 = percentile(frame_ms, 0.95)
    ocr = lambda rows: [r["ms_ocr"] for r in rows if r.get("ms_ocr") is not None]  # noqa: E731
    right = lambda rows: sum(1 for r in rows if r.get("right"))  # noqa: E731
    by_scan: dict[int, list] = {}
    for frame in sorted(frames, key=lambda f: (f.get("index", 0), f.get("order", 0))):
        by_scan.setdefault(frame.get("index", 0), []).append(frame)
    locks = {index: lock_of(items) for index, items in by_scan.items()}
    truths = {row["index"]: row.get("truth") for row in paced}
    out = {"scans": len(paced),
           "free_read_p50_ms": percentile(paced_ms, 0.5), "free_read_p95_ms": p95,
           "ocr_p50_ms": percentile(ocr(paced), 0.5), "ocr_p95_ms": percentile(ocr(paced), 0.95),
           "calm_p50_ms": percentile([r["ms"] for r in calm if r.get("ms") is not None and not r.get("error")], 0.5),
           "calm_p95_ms": percentile([r["ms"] for r in calm if r.get("ms") is not None and not r.get("error")], 0.95),
           "paid_read_p50_ms": paid_p50_ms,
           "scan_errors": errors, "scan_busy": busy,
           "frames": len(frames), "frame_p50_ms": percentile(frame_ms, 0.5), "frame_p95_ms": frame_p95,
           "frame_ocr_p95_ms": percentile(ocr(frames), 0.95),
           "frame_errors": frame_errors, "frame_busy": frame_busy,
           "locks_formed": sum(1 for lock in locks.values() if lock["locked"]),
           "locks_right": sum(1 for index, lock in locks.items() if lock["locked"] and same_number(lock["number"], truths.get(index))),
           "lock_reasons": frame_reasons(frames),
           "right_first_calm": right(calm), "right_first_paced": right(paced),
           "wrong_first_paced": sum(1 for r in paced if r.get("accepted") and not r.get("right")),
           "answer_mismatches": mismatches[:30], "breakdown": breakdown(paced),
           "picture_cache": picture_cache(paced),
           "error_codes": dict(Counter(str(r["error"]) for r in paced if r.get("error"))),
           "frame_error_codes": dict(Counter(str(f["error"]) for f in frames if f.get("error"))),
           "frame_queue_p95_ms": percentile([f["ms_reader_wait"] for f in frames if f.get("ms_reader_wait") is not None], 0.95),
           "per_scan": [{"index": r["index"], "game": r.get("game"), "ms": r.get("ms"), "error": r.get("error"),
                         "ms_ocr": r.get("ms_ocr"), "ms_reader_wait": r.get("ms_reader_wait"),
                         "accepted": r.get("accepted"), "right": r.get("right"),
                         "lock": locks.get(r["index"]), "frames": frame_reasons(by_scan.get(r["index"], []))}
                        for r in paced],
           "limits": {"free_read_p95_ms": FREE_READ_P95_LIMIT_MS, "frame_p95_ms": FRAME_P95_LIMIT_MS}}
    out["passes"] = bool(paced and p95 is not None and p95 <= FREE_READ_P95_LIMIT_MS
                         and (not frames or (frame_p95 is not None and frame_p95 <= FRAME_P95_LIMIT_MS))
                         and errors == 0 and busy == 0 and frame_errors == 0 and frame_busy == 0 and not mismatches)
    out["why"] = [] if out["passes"] else [reason for reason, failed in (
        (f"free-read p95 {p95} ms is over {FREE_READ_P95_LIMIT_MS:.0f} ms", p95 is None or p95 > FREE_READ_P95_LIMIT_MS),
        (f"pre-read frame p95 {frame_p95} ms is over {FRAME_P95_LIMIT_MS:.0f} ms",
         bool(frames) and (frame_p95 is None or frame_p95 > FRAME_P95_LIMIT_MS)),
        (f"{errors} reader errors on scans", errors), (f"{busy} scans refused as busy", busy),
        (f"{frame_errors} pre-read frame errors", frame_errors), (f"{frame_busy} frames refused as busy", frame_busy),
        (f"{len(mismatches)} scans answered differently from the calm pass", mismatches),
        ("no scans", not paced)) if failed]
    return out


def alert_due(scans: int, errors: int) -> bool:
    return scans >= ALERT_MIN_SCANS and errors > ALERT_SHARE * scans


def strip_frame(photo: bytes, shift: float = 0.0, scale: float = 1.0) -> bytes:
    """The number strip as the phone cuts and sends it: the guide box's bottom band, as a JPEG.
    ``shift`` moves the box (share of its height) and ``scale`` changes its size, like a hand moving."""
    from PIL import Image  # noqa: PLC0415
    with Image.open(io.BytesIO(photo)) as raw:
        image = raw.convert("RGB")
    width, height = image.size
    card_w = width * GUIDE_FILL * scale
    card_h = min(height, card_w * 88 / 63)
    left, top = (width - card_w) / 2, (height - card_h) / 2 + card_h * shift
    band = image.crop((round(left), round(top + card_h * STRIP_BAND[0]), round(left + card_w),
                       round(min(height, top + card_h * STRIP_BAND[1]))))
    if band.width > FRAME_WIDTH:
        band = band.resize((FRAME_WIDTH, max(1, round(band.height * FRAME_WIDTH / band.width))))
    buffer = io.BytesIO()
    band.save(buffer, "JPEG", quality=85)
    return buffer.getvalue()


def answer_allowed(row: Mapping[str, Any]) -> bool:
    """The label policy, as the replay applies it (app.recognition_label_policy decides)."""
    from .recognition_label_policy import EXCLUDED_LABEL_RUN_IDS, training_allowed  # noqa: PLC0415
    if not row.get("truth_number") or str(row.get("run_id")) in EXCLUDED_LABEL_RUN_IDS:
        return False
    if not training_allowed(row.get("label_provenance"), row.get("outcome")):
        return False
    read = str(row.get("read_language") or "").strip().lower()
    card = str(row.get("truth_language") or "English").strip().lower()
    return not (row.get("outcome") == "CORRECTED_BY_SEARCH" and read and read != "unknown" and read != card)


def deployments(reader_health: Mapping[str, Any] | None) -> dict[str, str | None]:
    """Which API and reader deployments a result was measured on (Railway sets these variables)."""
    return {"api": os.environ.get("RAILWAY_DEPLOYMENT_ID") or os.environ.get("RAILWAY_GIT_COMMIT_SHA"),
            "reader": str((reader_health or {}).get("deployment") or "") or None}


# --- The check -------------------------------------------------------------------------------------

async def _scan_photos(pool: Any, actor: UUID, settings: Any, limit: int) -> list[dict[str, Any]]:
    """The newest ``limit`` kept scan photos with an answer the label policy allows (bytes included)."""
    from .recognition_benchmark_api import PhotoUnavailable, read_kept_photo_bytes  # noqa: PLC0415
    from .recognition_free_path_benchmark import allowed_owner_ids  # noqa: PLC0415
    request_id = f"free-reader-speed-check:{uuid4()}"
    async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        own = {str(r["owner_id"]) for r in await connection.fetch(OWN_OWNERS_SQL, actor)}
    owners = [UUID(o) for o in sorted(allowed_owner_ids(own, settings))][:10]
    async with user_connection(pool, actor, request_id) as connection:      # the functions audit themselves
        photos = [dict(r) for r in await connection.fetch(PHOTOS_SQL, owners)]
        from . import benchmark_exclusions  # noqa: PLC0415 - Fable's data rule, 8 Dec 2026
        usable, _excluded = await benchmark_exclusions.read_and_apply(
            connection, owners, [dict(r) for r in await connection.fetch(ANSWERS_SQL, owners) if answer_allowed(r)])
        answers = {str(r["run_id"]): r for r in usable}
    latest: dict[str, dict] = {}
    for photo in photos:
        run_id = str(photo.get("run_id") or "")
        if run_id in answers and (run_id not in latest or str(photo["kept_at"]) > str(latest[run_id]["kept_at"])):
            latest[run_id] = photo
    chosen = sorted(latest.values(), key=lambda p: str(p["kept_at"]), reverse=True)
    out = []
    for photo in chosen:
        if len(out) >= limit:
            break
        try:
            data = await read_kept_photo_bytes(photo["object_key"], photo["sha256"], photo["size_bytes"])
        except PhotoUnavailable:
            continue
        truth = answers[str(photo["run_id"])]
        out.append({"data": data, "truth": truth.get("truth_number"),
                    "game": truth.get("truth_system") or truth.get("truth_game")})
    return out


async def _timed_read(read: Callable[[], Awaitable[dict]], timeout_s: float) -> tuple[dict | None, float, str | None]:
    began = time.perf_counter()
    try:
        record = await asyncio.wait_for(read(), timeout_s)
        return record, (time.perf_counter() - began) * 1000, None
    except Exception as exc:  # noqa: BLE001 - every failure is a measured error, never a stop
        text = str(exc)
        code = "BUSY" if "503" in text or "BUSY" in text else (type(exc).__name__ if not isinstance(exc, RuntimeError)
                                                                else text[:40])
        return None, (time.perf_counter() - began) * 1000, code


FRAME_JITTER = ((0.0, 1.0), (0.01, 0.99), (-0.01, 1.01), (0.02, 1.0), (-0.02, 0.98), (0.0, 1.02),
                (0.015, 1.0), (-0.015, 1.0))


def _scan_row(index: int, scan: Mapping[str, Any], record: dict | None, ms: float, error: str | None) -> dict:
    accepted = bool(record and record.get("would_accept"))
    return {"index": index, "game": scan.get("game"), "ms": round(ms, 1), "error": error, "truth": scan.get("truth"),
            "ms_ocr": (record or {}).get("ms_ocr"), "accepted": accepted,
            **{key: (record or {}).get(key) for key in BREAKDOWN_KEYS},
            "accepted_by": (record or {}).get("accepted_by"),
            "would_accept": accepted, "snapped_number": (record or {}).get("snapped_number"),
            "right": accepted and same_number((record or {}).get("snapped_number"), scan.get("truth"))}


async def run_check(pool: Any, actor: UUID, settings: Any = None, *, scans: int = SCANS, pace_s: float = PACE_S,
                    free_read: Callable | None = None, read_frame: Callable | None = None,
                    reader_probe: Callable | None = None, photos: list[dict] | None = None,
                    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                    early: Callable | None = None) -> dict[str, Any]:
    """Both passes; returns the result (also stored as the last result by ``run_and_store``)."""
    from . import free_number_reader, live_pre_read  # noqa: PLC0415
    settings = settings or get_settings()
    free_read = free_read or (lambda data: free_number_reader.free_read(
        pool, actor, f"free-reader-speed-check:{uuid4()}", data, settings))
    async def real_frame(data: bytes) -> dict:
        reply = await live_pre_read._read_strip(data, settings)
        async with user_connection(pool, actor, f"free-reader-speed-check:{uuid4()}") as connection:
            return await live_pre_read.judge_frame(connection, reply)
    read_frame = read_frame or real_frame

    async def real_early(record: dict) -> dict | None:
        from . import free_first  # noqa: PLC0415
        async with user_connection(pool, actor, f"free-reader-speed-check:{uuid4()}", readonly_snapshot=True) as connection:
            return await free_first.early_card(connection, record)
    early = early or (real_early if pool is not None else None)
    reader_probe = reader_probe or (lambda: reader_stats(settings))
    started, began = datetime.now(timezone.utc), time.perf_counter()
    photos = photos if photos is not None else await _scan_photos(pool, actor, settings, scans)
    frames = [[strip_frame(p["data"], shift, scale) for shift, scale in FRAME_JITTER[:FRAMES_PER_SCAN]]
              for p in photos]
    paid_p50 = await paid_read_p50(pool, actor) if pool is not None else None
    branches = {name: bool(getattr(settings, name, False)) for name in (
        "ocr_picture_signal_enabled", "ocr_free_first_number_picture", "ocr_free_first_number_name",
        "ocr_free_first_variant_picture")}
    before = await reader_probe()
    calm = []
    for index, scan in enumerate(photos):
        record, ms, error = await _timed_read(lambda: free_read(scan["data"]), SCAN_TIMEOUT_S)
        calm.append(_scan_row(index, scan, record, ms, error))
    paced: list[dict] = []
    frame_rows: list[dict] = []
    samples: list[dict] = []

    async def one_scan(index: int) -> None:
        record, ms, error = await _timed_read(lambda: free_read(photos[index]["data"]), SCAN_TIMEOUT_S)
        row = _scan_row(index, photos[index], record, ms, error)
        # The early sheet (8 Dec 2026): the server's part of time-to-first-card is the free read plus early_card.
        if early is not None and record and record.get("would_accept") and not error:
            card, early_ms, early_error = await _timed_read(lambda: early(record), SCAN_TIMEOUT_S)
            row.update(early_shown=card is not None and not early_error, ms_early_card=round(early_ms, 1))
        paced.append(row)

    sent: dict[int, int] = {}

    async def one_frame(index: int) -> None:
        order = sent[index] = sent.get(index, -1) + 1
        answer, ms, error = await _timed_read(lambda: read_frame(frames[index][order % len(frames[index])]),
                                              FRAME_TIMEOUT_S)
        frame_rows.append({"index": index, "order": order, "ms": round(ms, 1), "error": error,
                           **{k: (answer or {}).get(k) for k in ("number", "snap_distance", "confidence", "cause", "ms_ocr",
                                                                 "ms_reader_wait")}})

    async def sampler(stop: asyncio.Event) -> None:
        while not stop.is_set():
            sample = await reader_probe()
            if sample:
                samples.append(sample)
            try:
                await asyncio.wait_for(stop.wait(), 1.0)
            except asyncio.TimeoutError:
                pass

    stop = asyncio.Event()
    sampling = asyncio.create_task(sampler(stop))
    tasks = []
    clock = time.perf_counter()
    for at, kind, index in schedule(len(photos), pace_s):
        wait = at - (time.perf_counter() - clock)
        if wait > 0:
            await sleep(wait)
        tasks.append(asyncio.create_task(one_scan(index) if kind == "scan" else one_frame(index)))
    await asyncio.gather(*tasks)
    stop.set()
    await sampling
    after = await reader_probe()
    result = verdict(calm, sorted(paced, key=lambda r: r["index"]), frame_rows, paid_p50)
    result.update(
        mode="LIVE_SPEED_CHECK", started_at=started.isoformat(), seconds=round(time.perf_counter() - began, 1),
        pace_s=pace_s, frames_per_scan=FRAMES_PER_SCAN, branches_on=branches,
        reader=reader_peaks(before, samples, after), deployments=deployments(after or before),
        by_game=_by_game(paced), early_sheet=early_sheet_times(sorted(paced, key=lambda r: r["index"]), paid_p50),
        limits="Read only: no scan, inventory or listing is made; photos never leave the API.")
    return result


def early_sheet_times(paced: Sequence[Mapping[str, Any]], paid_p50_ms: float | None) -> dict[str, Any]:
    """Time to the first card on the early sheet, server side (the paced pass): the free read plus early_card, on
    the scans whose card would be shown early. The phone adds its upload and drawing (client timing "early",
    measured on the phone's own clock). Beside it: the paid reader's p50, which is when the card appears today."""
    shown = [r for r in paced if r.get("early_shown")]
    first = [float(r["ms"]) + float(r.get("ms_early_card") or 0) for r in shown]
    p50 = percentile(first, 0.5)
    return {"scans": len(paced), "accepted": sum(1 for r in paced if r.get("accepted")), "shown_early": len(shown),
            "first_card_p50_ms": p50, "first_card_p95_ms": percentile(first, 0.95),
            "early_card_p95_ms": percentile([float(r["ms_early_card"]) for r in shown], 0.95),
            "paid_p50_ms": paid_p50_ms, "saved_p50_ms": round(paid_p50_ms - p50, 1) if p50 is not None and paid_p50_ms else None}


async def paid_read_p50(pool: Any, actor: UUID) -> float | None:
    """The paid reader's median time over the last 7 days of real scans (the margin the free read has)."""
    try:
        async with user_connection(pool, actor, f"free-reader-speed-check:{uuid4()}", readonly_snapshot=True) as connection:
            row = await connection.fetchrow(PAID_P50_SQL)
        return round(float(row["p50"]), 1) if row and row["p50"] is not None else None
    except Exception:  # noqa: BLE001
        return None


def _by_game(rows: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    for row in rows:
        game = out.setdefault(str(row.get("game") or "?"), {"scans": 0, "right": 0, "errors": 0})
        game["scans"] += 1
        game["right"] += int(bool(row.get("right")))
        game["errors"] += int(bool(row.get("error")))
    return out


def reader_peaks(before: Mapping[str, Any] | None, samples: Sequence[Mapping[str, Any]],
                 after: Mapping[str, Any] | None) -> dict[str, Any]:
    """Peak memory and average CPU of the reader process over the paced pass (from its /v1/stats)."""
    if not before or not after:
        return {"available": False}
    seconds = max(1e-6, float(after.get("wall_s", 0)) - float(before.get("wall_s", 0)))
    cpu = max(0.0, float(after.get("cpu_s", 0)) - float(before.get("cpu_s", 0)))
    rss = [float(s.get("rss_mb") or 0) for s in [before, *samples, after]]
    return {"available": True, "cpu_avg_vcpu": round(cpu / seconds, 2),
            "rss_peak_mb": round(max([*rss, float(after.get("rss_peak_mb") or 0)]), 1),
            "in_flight_peak": max([int(s.get("in_flight") or 0) for s in [before, *samples, after]]),
            "busy_refusals": int(after.get("busy_refusals") or 0) - int(before.get("busy_refusals") or 0),
            "threads": after.get("threads"), "cpus": after.get("cpus"),
            "thread_settings": after.get("thread_settings"), "cpu_stat": after.get("cpu_stat")}


async def reader_stats(settings: Any) -> dict[str, Any] | None:
    """The reader's /v1/stats (process CPU seconds, memory, requests in flight); None if it has none."""
    import httpx  # noqa: PLC0415
    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            response = await client.get(str(settings.ocr_reader_url).rstrip("/") + "/v1/stats",
                                        headers={"X-OCR-Reader-Key": str(settings.ocr_reader_secret)})
        return response.json() if response.status_code == 200 else None
    except Exception:  # noqa: BLE001
        return None


async def run_and_store(pool: Any, actor: UUID, settings: Any = None, *, reason: str = "founder") -> dict[str, Any]:
    """Run the check and keep its result as the last result (private job state). Never raises."""
    try:
        result = await run_check(pool, actor, settings)
    except Exception as exc:  # noqa: BLE001
        result = {"mode": "LIVE_SPEED_CHECK", "passes": False, "why": [f"the check could not run: {type(exc).__name__}"],
                  "started_at": datetime.now(timezone.utc).isoformat()}
    result["reason"] = reason
    log.warning("FREE_READER_SPEED_CHECK passes=%s p95_ms=%s scan_errors=%s frame_errors=%s mismatches=%s reason=%s",
                result.get("passes"), result.get("free_read_p95_ms"), result.get("scan_errors"),
                result.get("frame_errors"), len(result.get("answer_mismatches") or []), reason)
    try:
        storage = _storage()
        if storage is not None:
            await asyncio.to_thread(storage.put_job_state, STATE_NAME, json.dumps(result, default=str).encode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        log.error("FREE_READER_SPEED_CHECK_NOT_STORED type=%s", type(exc).__name__)
    return result


def _storage():
    from .object_storage import ObjectStorageError, configured_object_storage  # noqa: PLC0415
    try:
        return configured_object_storage()
    except ObjectStorageError:
        return None


async def last_result() -> dict[str, Any] | None:
    storage = _storage()
    if storage is None:
        return None
    data = await asyncio.to_thread(storage.read_job_state, STATE_NAME)
    return json.loads(data) if data else None


def start(pool: Any, actor: UUID, settings: Any = None, *, reason: str = "founder") -> bool:
    """Start one check in the background; False when one is already running."""
    task = _running.get("task")
    if task is not None and not task.done():
        return False
    _running["task"] = asyncio.get_running_loop().create_task(run_and_store(pool, actor, settings, reason=reason))
    return True


# --- Watch loop: the error alert and the after-deploy check --------------------------------------

async def _reader_health(settings: Any) -> dict[str, Any] | None:
    import httpx  # noqa: PLC0415
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            response = await client.get(str(settings.ocr_reader_url).rstrip("/") + "/healthz")
        return response.json()
    except Exception:  # noqa: BLE001
        return None


async def watch_once(pool: Any, settings: Any, actor: UUID) -> dict[str, Any]:
    """One watch step: the error alert, then the after-deploy check if due. Returns what it did."""
    done: dict[str, Any] = {}
    async with user_connection(pool, actor, f"free-reader-watch:{uuid4()}", readonly_snapshot=True) as connection:
        # Every account's scans (tcg.free_reader_health_counts, 7 Dec 2026); the actor's own until applied.
        from .free_reader_health import counts  # noqa: PLC0415
        now_utc = datetime.now(timezone.utc)
        every = await counts(connection, now_utc - timedelta(seconds=ALERT_WINDOW_S), now_utc)
        if every is not None:
            scans, errors = int(every["shadow_ran"] or 0), int(every["reader_errors"] or 0)
            day = await counts(connection, now_utc - timedelta(days=1), now_utc)
            last_scan = day["last_scan_at"] if day is not None else None
        else:
            row = await connection.fetchrow(ERROR_RATE_SQL, ALERT_WINDOW_S)
            last_scan = await connection.fetchval(LAST_SCAN_SQL)
            scans, errors = int(row["scans"] or 0), int(row["errors"] or 0)
    done["alert"] = alert_due(scans, errors)
    await write_alert(pool, actor, done["alert"], {"scans": scans, "errors": errors, "window_s": ALERT_WINDOW_S})
    last = None
    try:
        last = await last_result()
    except Exception:  # noqa: BLE001
        pass
    now = deployments(await _reader_health(settings))
    changed = not last or (last.get("deployments") or {}) != now
    quiet = last_scan is None or (datetime.now(timezone.utc) - last_scan).total_seconds() > QUIET_S
    done["check_started"] = bool(changed and quiet and now.get("reader") is not None and start(
        pool, actor, settings, reason="after deploy"))
    return done


async def write_alert(pool: Any, actor: UUID, active: bool, metadata: dict[str, Any]) -> None:
    """Open or resolve the founder Action Required item for reader errors. Never raises."""
    from .action_required import resolve_action_required, upsert_action_required  # noqa: PLC0415
    from .channel_alerts import _admin_owner  # noqa: PLC0415
    try:
        async with user_connection(pool, actor, f"free-reader-alert:{uuid4()}") as connection:
            owner_id = await _admin_owner(connection)
            if owner_id is None:
                return
            if active:
                await upsert_action_required(
                    connection, owner_id=owner_id, category="AUTOMATION", code=ALERT_CODE, entity_type="OWNER",
                    entity_id=owner_id, dedupe_key="free_reader_errors:reader", severity="HIGH",
                    title="Free reader: reader errors on more than 10% of scans",
                    detail=f"In the last {ALERT_WINDOW_S // 60} minutes the free card-number reader failed on "
                           f"{metadata['errors']} of {metadata['scans']} scans. Scans still work (the paid "
                           "reader answers), but the free reader is not helping.",
                    recommended_action="Check the ocr-reader service (CPU, memory, restarts) and the last "
                                       "live-speed check on the founders' page.",
                    metadata=metadata)
            else:
                await resolve_action_required(connection, owner_id=owner_id, dedupe_key="free_reader_errors:reader",
                                              actor_user_id=actor)
        if active:
            log.warning("FREE_READER_ERROR_ALERT scans=%s errors=%s", metadata["scans"], metadata["errors"])
    except Exception as exc:  # noqa: BLE001
        log.error("FREE_READER_ALERT_FAILED type=%s", type(exc).__name__)


async def run_watch_loop(pool: Any, settings: Any) -> None:
    """Every WATCH_EVERY_S seconds; started only when TCG_FREE_READER_WATCH_ENABLED is on."""
    actor = UUID(str(settings.catalogue_maintenance_actor_user_id))
    await asyncio.sleep(120)                     # let the API settle after a deploy
    while True:
        try:
            await watch_once(pool, settings, actor)
        except Exception as exc:  # noqa: BLE001
            log.error("FREE_READER_WATCH_FAILED type=%s", type(exc).__name__)
        await asyncio.sleep(WATCH_EVERY_S)


# --- Founder routes --------------------------------------------------------------------------------

router = APIRouter(prefix="/api/v1/founder/recognition", tags=["recognition"],
                   dependencies=[Depends(require_platform_admin_request)])


@router.get("/free-reader-speed-check")
async def speed_check_result(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """The last live-speed check (time, pass, p95, errors), and whether one is running now."""
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id,
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
    task = _running.get("task")
    try:
        last = await last_result()
    except Exception:  # noqa: BLE001
        last = None
    return {"running": bool(task is not None and not task.done()), "last": last}


@router.post("/free-reader-speed-check/reader-timing")
async def reader_timing(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Diagnostic (7 Dec 2026): the newest kept scan photo's strip and lower reads timed on the reader at
    1, 2, 4 threads and ONNX Runtime's default, with the reader's CPU quota and throttling. About a minute."""
    import httpx  # noqa: PLC0415
    import base64  # noqa: PLC0415
    settings = get_settings()
    if not settings.ocr_reader_url or not settings.ocr_reader_secret:
        raise HTTPException(status_code=409, detail="The free reader is not configured")
    photos = await _scan_photos(request.app.state.db_pool, UUID(str(user.user_id)), settings, 1)
    if not photos:
        raise HTTPException(status_code=404, detail="No kept scan photo to time")
    async with httpx.AsyncClient(timeout=180.0) as client:
        response = await client.post(str(settings.ocr_reader_url).rstrip("/") + "/v1/timing",
                                     json={"image_b64": base64.b64encode(photos[0]["data"]).decode("ascii"),
                                           "threads": [1, 2, 4]},          # never the default: it throttles
                                     headers={"X-OCR-Reader-Key": str(settings.ocr_reader_secret)})
    if response.status_code != 200:
        raise HTTPException(status_code=502, detail=f"The reader answered {response.status_code}")
    return {"photo_game": photos[0].get("game"), **response.json()}


@router.post("/free-reader-speed-check", status_code=202)
async def speed_check_run(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Start a live-speed check now (about 5 minutes). One at a time."""
    settings = get_settings()
    if not settings.ocr_reader_url or not settings.ocr_reader_secret:
        raise HTTPException(status_code=409, detail="The free reader is not configured")
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id,
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
    if not start(request.app.state.db_pool, UUID(str(user.user_id)), settings, reason="founder"):
        raise HTTPException(status_code=409, detail="A live-speed check is already running")
    return {"started": True, "minutes": round((SCANS * PACE_S * 2) / 60)}
