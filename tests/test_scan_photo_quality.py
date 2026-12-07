"""On-phone photo checks: the scan request's optional capture_quality record.

Fake database only. The pixel checks themselves are exercised in
tests/ui/photo-quality.cjs (run below when Node.js is installed).
"""
from __future__ import annotations

import json
import logging
import shutil
import subprocess
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import BackgroundTasks

from app import recognition
from app import recognition_capture_quality as quality

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "backend" / "app" / "static"
IMAGE = "data:image/jpeg;base64," + "A" * 120
OWNER, RUN, USER = uuid4(), uuid4(), uuid4()

RECORD = {
    "checks_version": "pq1",
    "final": {"reason": "GLARE", "brightness": 151.2, "p10": 40, "p90": 250, "blur": 0.21,
              "contrast": 61.5, "glare": 0.031, "glare_body": 0.031, "corners_found": True,
              "side_ratio": 0.97, "corner_degrees": 1.4},
    "refusals": {"GLARE": 3},
    "straightened": True,
    "used_anyway": True,
}


def _request():
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=object())),
                           state=SimpleNamespace(request_id="req-1"))


def test_record_is_accepted_and_kept_small():
    payload = recognition.RecognitionRequest(image_data_url=IMAGE, capture_quality=RECORD)
    stored = payload.capture_quality.stored()
    assert stored["refusals"] == {"GLARE": 3}            # zero counts dropped
    assert stored["final"]["reason"] == "GLARE"
    assert stored["straightened"] is True and stored["used_anyway"] is True
    assert len(json.dumps(stored)) < 600


def test_old_clients_without_the_record_still_work():
    payload = recognition.RecognitionRequest(image_data_url=IMAGE)
    assert payload.capture_quality is None
    assert payload.force_refresh is False


@pytest.mark.parametrize("change", [
    {"unexpected": "free text"},                               # extra field
    {"checks_version": "PQ 1 with spaces"},                    # not a code
    {"checks_version": "x" * 40},                              # too long
    {"refusals": {"BLURRY": -1}},                              # negative
    {"refusals": {"SOMETHING_ELSE": 1}},                       # not our code
    {"refusals": {"GLARE": 5000}},                             # out of range
    {"final": {"reason": "Glare on the card — tilt it"}},     # hint text, not a code
    {"final": {"brightness": 900}},                            # out of range
    {"final": {"note": "anything"}},                           # extra metric
    {"straightened": "yes"},                                   # strict bool
    {"final": {"image": "data:image/jpeg;base64,AAAA"}},       # never an image
])
def test_malformed_record_is_dropped_not_stored_and_never_refuses_the_scan(change, caplog):
    bad = {**RECORD, **change}
    with caplog.at_level(logging.WARNING):
        payload = recognition.RecognitionRequest(image_data_url=IMAGE, capture_quality=bad)
    assert payload.capture_quality is None
    assert "CAPTURE_QUALITY_DROPPED" in caplog.text


def test_record_is_not_part_of_the_replay_key():
    # The idempotency key is built from engine, model, inventory and photo hash
    # only; the same photo with or without a record replays the same run.
    source = (ROOT / "backend/app/recognition.py").read_text()
    start = source.index("idempotency_key = (")
    key_block = source[start:source.index("if payload.force_refresh:", start)]
    assert "capture_quality" not in key_block
    assert "image.sha256" in key_block


class _Recorder:
    def __init__(self, fail=False):
        self.statements, self.fail = [], fail

    async def execute(self, sql, *args):
        if self.fail:
            raise RuntimeError("database refused")
        self.statements.append((sql, args))
        return "UPDATE 1"


def _patch_db(monkeypatch, recorder, calls):
    @asynccontextmanager
    async def connection(pool, user_id, request_id, **kwargs):
        calls.append((user_id, request_id))
        yield recorder

    monkeypatch.setattr(quality, "user_connection", connection)


def _fake_scan(answer, kept_values):
    async def fake(payload, request, user, downloads, capacity, stack, *, kept):
        kept.update(kept_values)
        return answer
    return fake


def _patch_route(monkeypatch, answer, kept_values):
    monkeypatch.setattr(recognition, "_recognize_card", _fake_scan(answer, kept_values))
    monkeypatch.setattr(recognition, "get_settings", lambda: SimpleNamespace())
    monkeypatch.setattr(recognition, "scan_capacity", lambda settings: {"per_user_max_in_flight": 2})
    monkeypatch.setattr(recognition, "schedule_scan_photo_keep", lambda *args, **kwargs: None)


@pytest.mark.asyncio
async def test_record_is_stored_on_the_new_scan_row_after_the_answer(monkeypatch):
    answer = {"run": {"id": str(RUN), "status": "NEEDS_REVIEW"}}
    _patch_route(monkeypatch, answer, {"owner_id": OWNER, "run_id": RUN})
    recorder, calls = _Recorder(), []
    _patch_db(monkeypatch, recorder, calls)
    tasks = BackgroundTasks()
    payload = recognition.RecognitionRequest(image_data_url=IMAGE, capture_quality=RECORD)
    result = await recognition.recognize_card(payload, _request(), SimpleNamespace(user_id=USER), tasks)
    assert result is answer and len(tasks.tasks) == 1 and recorder.statements == []   # after the answer
    await tasks()
    assert calls == [(USER, "req-1")]                       # as the seller, under their own access
    sql, args = recorder.statements[0]
    assert "provider_evidence=coalesce(provider_evidence,'{}'::jsonb)" in sql
    assert "coalesce(provider_evidence->'capture_quality','{}'::jsonb) || $1::jsonb" in sql   # merges: keeps client_ms
    assert "where id=$2 and owner_id=$3" in sql
    assert json.loads(args[0]) == payload.capture_quality.stored()
    assert args[1:] == (RUN, OWNER)


@pytest.mark.asyncio
async def test_no_record_no_write_and_replays_never_rewrite(monkeypatch):
    answer = {"run": {"id": str(RUN), "status": "EXACT_CANDIDATE"}}
    # Old client: nothing to store.
    _patch_route(monkeypatch, answer, {"owner_id": OWNER, "run_id": RUN})
    tasks = BackgroundTasks()
    await recognition.recognize_card(recognition.RecognitionRequest(image_data_url=IMAGE), _request(),
                                     SimpleNamespace(user_id=USER), tasks)
    assert tasks.tasks == []
    # Replay of an earlier run (this request created no row): nothing written.
    _patch_route(monkeypatch, answer, {})
    tasks = BackgroundTasks()
    await recognition.recognize_card(recognition.RecognitionRequest(image_data_url=IMAGE, capture_quality=RECORD),
                                     _request(), SimpleNamespace(user_id=USER), tasks)
    assert tasks.tasks == []


@pytest.mark.asyncio
async def test_storage_failure_is_logged_with_a_code_and_never_raises(monkeypatch, caplog):
    calls = []
    _patch_db(monkeypatch, _Recorder(fail=True), calls)
    with caplog.at_level(logging.WARNING):
        await quality.record_capture_quality(object(), USER, "req-1", owner_id=OWNER, run_id=RUN,
                                             capture_quality={"checks_version": "pq1"})
    assert "CAPTURE_QUALITY_NOT_RECORDED" in caplog.text and "RuntimeError" in caplog.text
    # Broken scheduling input never raises either.
    quality.schedule_record(BackgroundTasks(), None, None, {"run_id": RUN},
                            quality.CaptureQuality(checks_version="pq1"))


def test_scanner_sends_the_record_only_with_card_scans():
    shared = (STATIC / "scanner-flow.js").read_text(encoding="utf-8")
    assert "body.capture_quality = item.captureQuality" in shared
    assert '"/api/v1/grading-certificates/scan"' in shared
    assert "capture_quality" not in shared[shared.index("async recogniseSlab("):shared.index("async lookupSlab(")]
    assert "prepareCardShot(this.video, this.crop(), {mode: this.mode, live: true, cardSeen})" in shared
    assert 'data-action="anyway"' in shared and "Use this photo anyway" in shared
    for page in ("owner-recognition.js", "recognition-scanner.js"):
        assert "capture_quality:" in (STATIC / page).read_text(encoding="utf-8")


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_photo_checks_and_straightening_in_node():
    completed = subprocess.run(["node", str(ROOT / "tests/ui/photo-quality.cjs")],
                               capture_output=True, text=True, timeout=120)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "photo quality checks passed" in completed.stdout


def test_camera_frame_size_is_kept_and_bounded():
    from app.recognition_capture_quality import CaptureQuality
    stored = CaptureQuality.model_validate({"checks_version": "pq1", "camera_width": 3840,
                                            "camera_height": 2160}).stored()
    assert (stored["camera_width"], stored["camera_height"]) == (3840, 2160)
    assert "camera_width" not in CaptureQuality.model_validate({"checks_version": "pq1"}).stored()
    import pydantic
    for bad in (0, 10001, "wide"):
        with pytest.raises(pydantic.ValidationError):
            CaptureQuality.model_validate({"checks_version": "pq1", "camera_width": bad})


def test_scanner_asks_for_4k_and_records_the_camera_frame():
    js = (Path(__file__).resolve().parents[1] / "backend" / "app" / "static" / "scanner-flow.js").read_text(encoding="utf-8")
    assert "width: {ideal: bestSize ? long : 3840}, height: {ideal: bestSize ? short : 2160}" in js
    assert "record.camera_width = camera.width; record.camera_height = camera.height;" in js


# --- pq2: the camera as it really is, small print, best frame ----------------

PQ2 = {
    "checks_version": "pq2",
    "final": {"reason": "NUMBER_UNREADABLE", "blur": 0.31, "corners_found": False,
              "number_detail": 0.213, "name_detail": 0.402},
    "refusals": {"NUMBER_UNREADABLE": 4, "TOO_SMALL": 1},
    "straightened": False, "used_anyway": True,
    "camera_width": 2160, "camera_height": 3840, "photo_width": 1071, "photo_height": 1496, "burst_frames": 5,
    "frame_rate": 30, "focus_mode": "continuous", "focus_distance": 0.235,
    "focus_distance_min": 0.1, "focus_distance_max": 10, "zoom": 2, "zoom_max": 8,
    "device_class": "ANDROID", "zoom_applied": True, "focus_applied": False, "focus_code": "REJECTED",
    "tap_focus": True, "distance_path": "ZOOM", "resolution_code": "FELL_BACK_1080P",
}


def test_pq2_record_is_accepted_whole_and_stays_small():
    payload = recognition.RecognitionRequest(image_data_url=IMAGE, capture_quality=PQ2)
    stored = payload.capture_quality.stored()
    assert stored == PQ2
    assert len(json.dumps(stored)) < 900


def test_pq1_record_from_an_old_scanner_is_still_accepted_unchanged():
    stored = recognition.RecognitionRequest(image_data_url=IMAGE, capture_quality=RECORD).capture_quality.stored()
    assert stored == {**RECORD, "final": RECORD["final"], "refusals": {"GLARE": 3}}
    assert not {"frame_rate", "zoom", "device_class", "photo_width", "zoom_applied"} & set(stored)
    with_camera = {**RECORD, "camera_width": 1080, "camera_height": 1920}     # PR 1239 shape
    assert recognition.RecognitionRequest(image_data_url=IMAGE, capture_quality=with_camera).capture_quality.stored() == with_camera


@pytest.mark.parametrize("change", [
    {"frame_rate": -1}, {"frame_rate": 1001}, {"frame_rate": "30"},
    {"zoom": -0.1}, {"zoom": 1001}, {"zoom_max": "8x"},
    {"focus_distance": -1}, {"focus_distance_min": 1001}, {"focus_distance_max": None, "focus_distance": "near"},
    {"focus_mode": "auto"}, {"focus_mode": "continuous; drop table"},
    {"device_class": "Pixel 9 Pro"}, {"device_class": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X)"},
    {"distance_path": "CLOSE"}, {"zoom_code": "NotSupportedError: zoom"}, {"focus_code": "x"},
    {"resolution_code": "4K"}, {"zoom_applied": "yes"}, {"focus_applied": 1}, {"tap_focus": "true"},
    {"photo_width": 0}, {"photo_height": 10001}, {"burst_frames": 0}, {"burst_frames": 21}, {"burst_frames": 2.5},
    {"user_agent": "Mozilla/5.0"}, {"camera_label": "Back Triple Camera"}, {"image": "data:image/jpeg;base64,AAAA"},
    {"final": {"number_detail": -0.1}}, {"final": {"number_detail": 11}}, {"final": {"name_detail": "sharp"}},
    {"final": {"reason": "NUMBER_TOO_SMALL"}}, {"refusals": {"NUMBER_UNREADABLE": -1}},
    {"refusals": {"TOO_SMALL": 1001}}, {"refusals": {"OUT_OF_FOCUS": 1}},
])
def test_malformed_pq2_record_is_dropped_and_never_refuses_the_scan(change, caplog):
    with caplog.at_level(logging.WARNING):
        payload = recognition.RecognitionRequest(image_data_url=IMAGE, capture_quality={**PQ2, **change})
    assert payload.capture_quality is None
    assert payload.image_data_url == IMAGE
    assert "Mozilla" not in caplog.text and "Triple" not in caplog.text and "drop table" not in caplog.text


def test_new_reasons_count_as_refusals_and_absent_camera_fields_are_not_stored():
    stored = quality.CaptureQuality.model_validate({
        "checks_version": "pq2", "final": {"reason": "TOO_SMALL"}, "refusals": {"TOO_SMALL": 2, "BLURRY": 0}}).stored()
    assert stored == {"checks_version": "pq2", "final": {"reason": "TOO_SMALL"}, "refusals": {"TOO_SMALL": 2},
                      "straightened": False, "used_anyway": False}


def test_scanner_capture_side_wiring():
    js = (STATIC / "scanner-flow.js").read_text(encoding="utf-8")
    css = (STATIC / "scanner-flow.css").read_text(encoding="utf-8")
    assert 'version: "pq5"' in js
    # Focus and zoom are asked for, and a refusal is caught.
    assert 'apply({advanced: [{focusMode: "continuous"}]})' in js and "{advanced: [{zoom: target}]}" in js
    assert 'this.video.addEventListener("click", event => this.focusAt(event))' in js
    # The smaller guide is for raw cards on phones in portrait only.
    assert '.dr-scanner[data-mode="RAW"][data-guide="far"] .dr-scan-guide' in css and "min(60%" in css
    # The limit says it is provisional and names the script that sets it.
    assert "PROVISIONAL" in js and "photo_sharpness_calibration.py" in js
    # The user agent is only ever turned into our own word.
    assert js.count("navigator.userAgent") == 1
    # The slab path is untouched: no photo checks, no record, no burst.
    slab = js[js.index("async captureSlabQr("):js.index("async lookupSlab(")]
    assert "prepareCardShot" not in slab and "captureBurst" not in slab and "capture_quality" not in slab


def test_pq5_number_strip_is_the_sharpness_gate_and_refused_frames_are_logged():
    js = (Path(__file__).resolve().parents[1] / "backend/app/static/scanner-flow.js").read_text(encoding="utf-8")
    assert "sharpNumberDetail: 0.40};" in js                   # the strip's own limit overrules whole-card blur
    assert "(check.frames ||= []).push(frame);" in js and "record.refused_frames = frames.slice(-10);" in js


def test_card_size_tilt_and_time_on_card_are_logged_and_bounded():
    """7 Dec 2026 (Fable step B, logging only): fill, tilt and time from card shown to photo."""
    record = quality.CaptureQuality(checks_version="pq5", final={"card_width_share": 0.93, "tilt_degrees": 4.2},
                                    card_shown_ms=1834)
    stored = record.stored()
    assert stored["final"] == {"card_width_share": 0.93, "tilt_degrees": 4.2} and stored["card_shown_ms"] == 1834
    for bad in ({"final": {"card_width_share": 3.0}}, {"final": {"tilt_degrees": -1.0}}, {"card_shown_ms": 0},
                {"card_shown_ms": 700000}):
        with pytest.raises(Exception):
            quality.CaptureQuality(checks_version="pq5", **bad)
