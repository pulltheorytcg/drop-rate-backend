"""On-phone photo checks, as recorded on the scan row.

The scanner checks each card photo on the phone before sending it (blur,
glare, too dark/bright, too angled, too small, number too smeared to read)
and straightens a tilted card. It sends a
small record of OUR OWN reason codes and rounded numbers with the scan. That
record is advice telemetry only: it never changes recognition, and a missing
or malformed record never refuses a scan (old clients send none).

Stored as ``tcg.recognition_runs.provider_evidence["capture_quality"]`` after
the answer is sent, only for a run this request created (never on a replay).
"""
from __future__ import annotations

import json
import logging
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .db import user_connection

log = logging.getLogger(__name__)

QualityReason = Literal["BLURRY", "GLARE", "TOO_DARK", "TOO_BRIGHT", "TOO_ANGLED", "TOO_SMALL", "NUMBER_UNREADABLE"]
_STRICT = ConfigDict(extra="forbid", strict=True)


class CaptureQualityMetrics(BaseModel):
    """The checked photo's own numbers (rounded on the phone)."""

    model_config = _STRICT

    reason: QualityReason | None = None
    brightness: float | None = Field(default=None, ge=0, le=255)
    p10: float | None = Field(default=None, ge=0, le=255)
    p90: float | None = Field(default=None, ge=0, le=255)
    blur: float | None = Field(default=None, ge=0, le=1)
    contrast: float | None = Field(default=None, ge=0, le=255)
    glare: float | None = Field(default=None, ge=0, le=1)
    glare_body: float | None = Field(default=None, ge=0, le=1)
    # Plan 25: a clearly sharp number strip overruled the whole-card blur score.
    blur_overruled: bool | None = None
    corners_found: bool | None = None
    side_ratio: float | None = Field(default=None, ge=0, le=1)
    corner_degrees: float | None = Field(default=None, ge=0, le=180)
    # Small-print sharpness of the number strip and the name band (pq2).
    number_detail: float | None = Field(default=None, ge=0, le=10)
    name_detail: float | None = Field(default=None, ge=0, le=10)
    # 7 Dec 2026 (Fable step B, logging only): the found card's width as a share of the guide, and the
    # bottom edge's tilt in degrees (only when the card's corners were found).
    card_width_share: float | None = Field(default=None, ge=0, le=2)
    tilt_degrees: float | None = Field(default=None, ge=0, le=180)


class CaptureQualityRefusals(BaseModel):
    """How many photos of this card the phone refused, by our reason code."""

    model_config = _STRICT

    BLURRY: int = Field(default=0, ge=0, le=1000)
    GLARE: int = Field(default=0, ge=0, le=1000)
    TOO_DARK: int = Field(default=0, ge=0, le=1000)
    TOO_BRIGHT: int = Field(default=0, ge=0, le=1000)
    TOO_ANGLED: int = Field(default=0, ge=0, le=1000)
    TOO_SMALL: int = Field(default=0, ge=0, le=1000)
    NUMBER_UNREADABLE: int = Field(default=0, ge=0, le=1000)


class RefusedFrame(BaseModel):
    """One frame the phone refused, with its own scores (pq5, 5 Dec 2026)."""

    model_config = _STRICT

    reason: QualityReason
    blur: float | None = Field(default=None, ge=0, le=1)
    number_detail: float | None = Field(default=None, ge=0, le=10)
    contrast: float | None = Field(default=None, ge=0, le=255)
    glare: float | None = Field(default=None, ge=0, le=1)


class CaptureQuality(BaseModel):
    model_config = _STRICT

    checks_version: str = Field(min_length=1, max_length=16, pattern=r"^[a-z0-9._-]+$")
    final: CaptureQualityMetrics = Field(default_factory=CaptureQualityMetrics)
    refusals: CaptureQualityRefusals = Field(default_factory=CaptureQualityRefusals)
    straightened: bool = False
    used_anyway: bool = False
    # The camera frame the photo was cut from (3 Dec 2026: a 404 px capture).
    camera_width: int | None = Field(default=None, ge=1, le=10000)
    camera_height: int | None = Field(default=None, ge=1, le=10000)
    # The photo as sent, and how many live frames were scored to choose it.
    photo_width: int | None = Field(default=None, ge=1, le=10000)
    photo_height: int | None = Field(default=None, ge=1, le=10000)
    burst_frames: int | None = Field(default=None, ge=1, le=20)
    gate: CaptureGateRecord | None = None
    # 7 Dec 2026 (logging only): ms from the card first seen in the guide to this photo.
    card_shown_ms: int | None = Field(default=None, ge=1, le=600000)
    # What the camera said it was giving and could do (pq2): numbers and our
    # own codes only. Never the user agent, a camera label or any free text.
    frame_rate: float | None = Field(default=None, ge=0, le=1000)
    focus_mode: Literal["continuous", "single-shot", "manual", "none"] | None = None
    focus_distance: float | None = Field(default=None, ge=0, le=1000)
    focus_distance_min: float | None = Field(default=None, ge=0, le=1000)
    focus_distance_max: float | None = Field(default=None, ge=0, le=1000)
    zoom: float | None = Field(default=None, ge=0, le=1000)
    zoom_max: float | None = Field(default=None, ge=0, le=1000)
    # 7 Dec 2026: the zoom range and which back camera (a class from the label; never the label itself
    # or the deviceId), and whether the capture trial selected a lens.
    zoom_min: float | None = Field(default=None, ge=0, le=1000)
    camera_lens: Literal["TRIPLE", "DUAL_WIDE", "DUAL", "WIDE", "ULTRA_WIDE", "TELEPHOTO", "OTHER"] | None = None
    lens_code: Literal["SELECTED", "ALREADY", "NOT_FOUND", "FAILED"] | None = None
    device_class: Literal["IPHONE", "ANDROID", "DESKTOP"] | None = None
    # What we asked the camera for and whether it took it.
    zoom_applied: bool | None = None
    zoom_code: Literal["NOT_OFFERED", "REJECTED"] | None = None
    focus_applied: bool | None = None
    focus_code: Literal["NOT_OFFERED", "REJECTED"] | None = None
    tap_focus: bool | None = None
    distance_path: Literal["ZOOM", "SMALL_GUIDE", "UNCHANGED"] | None = None
    resolution_code: Literal["FELL_BACK_1080P", "FALLBACK_REJECTED", "REOPENED_BEST"] | None = None
    # Plan 25 (4 Dec 2026): the guide crop at the camera's own resolution, how the
    # photo was taken, and the collector number's height in the photo sent.
    crop_width: int | None = Field(default=None, ge=1, le=20000)
    crop_height: int | None = Field(default=None, ge=1, le=20000)
    capture_path: Literal["VIDEO_FRAME", "STILL"] | None = None
    number_px: int | None = Field(default=None, ge=1, le=500)
    refused_frames: list[RefusedFrame] | None = Field(default=None, max_length=10)
    # 9 Dec 2026: a pane check's upload (a stock or shop picture sent through the scanner to test it), never a phone
    # photo: benchmarks, replays and the labelling queue leave it out (app.benchmark_exclusions).
    test_upload: bool | None = None

    def stored(self) -> dict[str, Any]:
        """Compact form for the scan row: unset numbers and zero counts dropped."""
        data = self.model_dump(mode="json")
        data["final"] = {key: value for key, value in data["final"].items() if value is not None}
        data["refusals"] = {key: value for key, value in data["refusals"].items() if value}
        kept = ("checks_version", "final", "refusals", "straightened", "used_anyway")
        return {key: value for key, value in data.items() if key in kept or value is not None}


class CaptureGateRecord(BaseModel):
    """The capture gate at the photo (7 Dec 2026, Fable step C), founder and test scans only: the
    preview's sharpness (variance of the Laplacian at 1000 px) of the bottom band and the whole guide,
    the card's fill of the guide, the cue shown last, whether the gate was ready, and how the photo was
    taken (ready, a manual press, or automatically after waiting)."""

    model_config = _STRICT

    cue: Literal["READY", "HOLD_STEADY", "MOVE_BACK", "MOVE_CLOSER"] | None = None
    sharp_bottom: float | None = Field(default=None, ge=0, le=100_000)
    sharp_guide: float | None = Field(default=None, ge=0, le=100_000)
    fill: float | None = Field(default=None, ge=0, le=3)
    ready: bool | None = None
    taken: Literal["READY", "PRESS", "AUTO_ANYWAY"] | None = None
    waited_ms: int | None = Field(default=None, ge=0, le=600_000)


class PreReadLock(BaseModel):
    """The live pre-read's lock for this photo (Plan 25, 6 Dec 2026), founder scans only.

    The number shown in the green guide, how many matching reads locked it
    (2 only when every one was an exact library number, else 3), whether they
    were exact, how many frames were read before it, and how long it took.
    Kept so a phone test shows whether a 2-read lock was ever wrong.
    """

    model_config = _STRICT

    number: str = Field(min_length=1, max_length=32)
    agree: int = Field(ge=2, le=5)
    exact: bool
    frames: int = Field(ge=0, le=500)
    lock_ms: int = Field(ge=0, le=600_000)


class PreReadStats(BaseModel):
    """How the live pre-read ran for this photo (phone test 6 Dec 2026): frames sent and answered,
    frames with no strip to cut, replies dropped as too slow, strips the server refused (422)."""

    model_config = _STRICT

    on: bool
    sent: int = Field(ge=0, le=10_000)
    answered: int = Field(ge=0, le=10_000)
    no_strip: int = Field(ge=0, le=10_000)
    timeouts: int = Field(ge=0, le=10_000)
    refused: int = Field(ge=0, le=10_000)
    # Overnight 6-7 Dec, step 4: why a lock did (not) form. Optional, so older phones still send.
    numbered: int | None = Field(default=None, ge=0, le=10_000)       # answers carrying a valid number
    exact: int | None = Field(default=None, ge=0, le=10_000)          # of those, exact and confident
    best_agree: int | None = Field(default=None, ge=0, le=10_000)     # most matching reads in the window
    causes: dict[str, int] | None = Field(default=None, max_length=8)  # silence causes of the other answers
    reply_ms_p50: int | None = Field(default=None, ge=0, le=600_000)
    first_number_ms: int | None = Field(default=None, ge=0, le=600_000)
    numbers: list[str] | None = Field(default=None, max_length=5)      # distinct numbers read (card numbers)
    from_capture: int | None = Field(default=None, ge=0, le=10)        # the taken photo's band read in the vote


class EarlySheetTiming(BaseModel):
    """The early sheet (8 Dec 2026), as the phone measured it on its own clock: shutter to the first card drawn,
    whose card that was, whether the seller acted before the paid answer, and whether the paid answer agreed."""

    model_config = _STRICT

    first_card_ms: int = Field(ge=0, le=600_000)
    first_card_by: Literal["free", "paid"]
    shown_early: bool
    printings: int = Field(default=0, ge=0, le=50)
    acted_before_paid: bool = False
    agreed: bool | None = None


class ClientTiming(BaseModel):
    """How long the seller waited, by stage, as the phone measured it (scan test 4 Dec 2026).

    Milliseconds from the shutter to the reading request, the request to its
    answer, the answer to the result being drawn, and from the shutter to the
    instant guess being shown (null when none was shown). Numbers only.
    """

    model_config = _STRICT

    capture_to_request: int = Field(ge=0, le=600_000)
    request_to_response: int = Field(ge=0, le=600_000)
    response_to_render: int = Field(ge=0, le=600_000)
    quick_shown_at: int | None = Field(default=None, ge=0, le=600_000)
    pre_read: PreReadLock | None = None
    pre_read_stats: PreReadStats | None = None
    early: EarlySheetTiming | None = None
    # 8 Dec 2026: whether this scan ran with the server's scan settings or the scanner's defaults
    # (GET /recognition/status failed: settings_status is its HTTP status, 0 when there was no answer).
    settings: Literal["server", "defaults", "pending"] | None = None
    settings_status: int | None = Field(default=None, ge=0, le=599)


# Merged into the run's capture record as capture_quality.client_ms (the record
# itself is written with the reading request, before these times exist).
CLIENT_TIMING_SQL = """
update tcg.recognition_runs
set provider_evidence=coalesce(provider_evidence,'{}'::jsonb)
    || jsonb_build_object('capture_quality',
         coalesce(provider_evidence->'capture_quality','{}'::jsonb) || jsonb_build_object('client_ms',$1::jsonb))
where id=$2 and owner_id=$3
returning id
"""


RECORD_SQL = """
update tcg.recognition_runs
set provider_evidence=coalesce(provider_evidence,'{}'::jsonb)
    || jsonb_build_object('capture_quality',
         coalesce(provider_evidence->'capture_quality','{}'::jsonb) || $1::jsonb)
where id=$2 and owner_id=$3
"""
# Phone test 6 Dec 2026: this record is written after the answer is sent, and the phone's
# client_ms (with the pre-read lock) often lands first. It merges, so client_ms survives
# (it was replaced in 33 of 34 scans).


async def record_capture_quality(pool: Any, user_id: Any, request_id: str, *, owner_id: Any,
                                 run_id: Any, capture_quality: dict[str, Any]) -> None:
    """Merge the record into the scan's evidence, as the seller. Never raises."""
    try:
        async with user_connection(pool, user_id, request_id) as connection:
            await connection.execute(RECORD_SQL, json.dumps(capture_quality), run_id, owner_id)
    except Exception as exc:  # noqa: BLE001 - telemetry must never fail a scan
        log.warning("CAPTURE_QUALITY_NOT_RECORDED run_id=%s code=%s", run_id, type(exc).__name__)


def schedule_record(background_tasks: Any, request: Any, user: Any, kept: dict[str, Any],
                    capture_quality: CaptureQuality | None) -> None:
    """Queue the record after the answer is sent, for a run made by this request only."""
    try:
        if background_tasks is None or capture_quality is None or not kept or not kept.get("run_id"):
            return
        background_tasks.add_task(
            record_capture_quality, request.app.state.db_pool, user.user_id, str(request.state.request_id),
            owner_id=kept["owner_id"], run_id=kept["run_id"], capture_quality=capture_quality.stored())
    except Exception as exc:  # noqa: BLE001
        log.warning("CAPTURE_QUALITY_NOT_RECORDED code=SCHEDULE_%s", type(exc).__name__)
