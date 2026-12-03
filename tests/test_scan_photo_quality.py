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
    assert "jsonb_build_object('capture_quality',$1::jsonb)" in sql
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
    assert "prepareCardShot(this.video, this.crop(), {mode: this.mode})" in shared
    assert 'data-action="anyway"' in shared and "Use anyway" in shared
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
    assert "width: {ideal: 3840}, height: {ideal: 2160}" in js
    assert "record.camera_width = camera.width; record.camera_height = camera.height;" in js
