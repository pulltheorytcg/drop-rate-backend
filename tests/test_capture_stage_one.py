"""Plan 25 stage one (4 Dec 2026): calibrated photo checks, bigger photos, measured on every scan."""
from __future__ import annotations

import io
from pathlib import Path

import pytest
from PIL import Image

from app import recognition_cardsight as rcs
from app import recognition_scoreboard as board
from app import recognition_speed
from app.recognition_capture_quality import CaptureQuality
from app.settings import Settings

ROOT = Path(__file__).resolve().parents[1]
CAPTURE_ENV = ("TCG_CAPTURE_BLUR_LIMIT_BPS", "TCG_CAPTURE_NUMBER_DETAIL_LIMIT_BPS", "TCG_CAPTURE_OUTPUT_LONG_EDGE",
               "TCG_CAPTURE_JPEG_QUALITY_PCT", "TCG_CAPTURE_STILL_LONG_EDGE", "TCG_CAPTURE_USE_ANYWAY_AFTER",
               "TCG_CAPTURE_SHARP_NUMBER_DETAIL_BPS", "TCG_CARDSIGHT_IMAGE_MAX_SIDE")


def base_env(monkeypatch):
    for name in CAPTURE_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TCG_DATABASE_URL", "postgresql://example")
    monkeypatch.setenv("TCG_AUTH_ISSUER", "https://example.test/auth/v1")
    monkeypatch.setenv("TCG_AUTH_AUDIENCE", "authenticated")
    monkeypatch.setenv("TCG_SUPABASE_PUBLISHABLE_KEY", "sb_publishable_test")


def test_the_scanner_is_told_the_calibrated_capture_settings(monkeypatch):
    base_env(monkeypatch)
    capture = recognition_speed.client_scan_settings(Settings.from_env())["capture"]
    assert capture == {"blur_limit": 0.32, "number_detail_limit": 0.4, "output_long_edge": 2800, "jpeg_quality": 0.92,
                       "still_long_edge": 2560, "use_anyway_after": 2, "sharp_number_detail": 0.4}


def test_capture_settings_are_settings_not_constants(monkeypatch):
    base_env(monkeypatch)
    monkeypatch.setenv("TCG_CAPTURE_BLUR_LIMIT_BPS", "7500")
    monkeypatch.setenv("TCG_CAPTURE_OUTPUT_LONG_EDGE", "1500")
    monkeypatch.setenv("TCG_CAPTURE_JPEG_QUALITY_PCT", "88")
    capture = recognition_speed.client_scan_settings(Settings.from_env())["capture"]
    assert (capture["blur_limit"], capture["output_long_edge"], capture["jpeg_quality"]) == (0.75, 1500, 0.88)
    monkeypatch.setenv("TCG_CAPTURE_OUTPUT_LONG_EDGE", "9000")
    with pytest.raises(RuntimeError):
        Settings.from_env()


def test_the_record_keeps_crop_size_capture_path_and_number_height():
    stored = CaptureQuality.model_validate({
        "checks_version": "pq3", "final": {"blur": 0.41, "number_detail": 0.7, "blur_overruled": True},
        "crop_width": 1462, "crop_height": 2042, "capture_path": "STILL", "number_px": 33,
        "photo_width": 1466, "photo_height": 2048}).stored()
    assert (stored["crop_width"], stored["crop_height"], stored["capture_path"], stored["number_px"]) == (1462, 2042, "STILL", 33)
    assert stored["final"]["blur_overruled"] is True
    import pydantic
    for bad in ({"capture_path": "SCREENSHOT"}, {"number_px": 0}, {"crop_width": 20001}):
        with pytest.raises(pydantic.ValidationError):
            CaptureQuality.model_validate({"checks_version": "pq3", **bad})


def test_the_scoreboard_shows_refusals_used_anyway_capture_path_and_number_height():
    def row(quality):
        return {"game": "ONE_PIECE_CARD_GAME", "slab": False, "sleeved": False, "status": "NEEDS_REVIEW",
                "card_number": "OP01-016", "card_number_confidence": 0.9, "whole_scan_ms": 1000, "ai_reading_ms": 900,
                "capture_quality": quality, "outcome": None, "answered": False, "sel_rank": None, "first_rank": 1}
    rows = [row({"refusals": {"BLURRY": 2}, "used_anyway": True, "capture_path": "VIDEO_FRAME", "number_px": 24}),
            row({"refusals": {}, "used_anyway": False, "capture_path": "STILL", "number_px": 40}),
            row({"refusals": {}, "used_anyway": False, "capture_path": "VIDEO_FRAME", "number_px": 33})]
    checks = board.build_scoreboard(rows)["total"]["photo_checks"]
    assert checks["refusals_by_reason"]["BLURRY"] == 2 and checks["scans_with_a_refusal"] == 1
    assert checks["used_anyway"] == 1
    assert checks["capture_path"] == {"VIDEO_FRAME": 2, "STILL": 1}
    assert checks["collector_number_px"]["scans"] == 3 and checks["collector_number_px"]["p50"] == 33


def test_cardsight_image_size_is_a_setting_and_stays_1024_by_default(monkeypatch):
    big = Image.new("RGB", (1466, 2048), (200, 100, 50))
    buffer = io.BytesIO()
    big.save(buffer, format="JPEG")
    monkeypatch.setattr(rcs, "cardsight_max_side", lambda: 1024)
    data, _ = rcs.crop_card_image(buffer.getvalue())
    assert max(Image.open(io.BytesIO(data)).size) <= 1024
    monkeypatch.setattr(rcs, "cardsight_max_side", lambda: 1600)
    data, _ = rcs.crop_card_image(buffer.getvalue())
    assert 1024 < max(Image.open(io.BytesIO(data)).size) <= 1600


def test_scanner_wiring_for_stage_one():
    js = (ROOT / "backend/app/static/scanner-flow.js").read_text(encoding="utf-8")
    assert "applyCaptureSettings(settings.capture)" in js
    # Never trapped: live capture offers "Use this photo anyway" after a couple of refusals.
    assert "check.attempts >= CAPTURE.anywayAfter" in js and ">Use this photo anyway</button>" in js
    # Android stills only where the camera gives a larger, same-view, passing photo; else the frame.
    assert "new ImageCapture(track).takePhoto()" in js and "sameView(this.video, rect, bitmap, mapped)" in js
    assert 'if (!shot.quality.ok) return null;' in js and "if (!(k >= 1.05)) return null;" in js
    # Every scan records the native crop, the capture path and the number height.
    assert "record.crop_width = shot.crop.width" in js and "record.number_px = numberPx" in js


def test_refused_frames_keep_their_own_scores_pq5():
    """5 Dec 2026: only refusal counts were kept, so blur refusals could not be checked afterwards."""
    from app.recognition_capture_quality import CaptureQuality
    quality = CaptureQuality.model_validate({
        "checks_version": "pq5", "final": {"blur": 0.27, "number_detail": 0.82},
        "refusals": {"BLURRY": 1},
        "refused_frames": [{"reason": "BLURRY", "blur": 0.34, "number_detail": 0.31, "contrast": 40.5, "glare": 0.0}]})
    stored = quality.stored()
    assert stored["refused_frames"][0]["reason"] == "BLURRY" and stored["refused_frames"][0]["blur"] == 0.34
    import pytest
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        CaptureQuality.model_validate({"checks_version": "pq5",
                                       "refused_frames": [{"reason": "BLURRY"}] * 11})
