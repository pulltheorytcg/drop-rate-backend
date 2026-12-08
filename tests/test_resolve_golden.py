"""Golden test for the plain (non-streaming) POST /api/v1/recognition/resolve (Fable, 8 Dec 2026).

The early sheet (#1517) moved the body of recognize_card into _resolve() so a streaming request can share it.
This test drives the real route through FastAPI on the free-first replay fixtures and the error cases, and
compares EVERYTHING the phone and the database see against tests/fixtures/resolve_golden_20261208.json, which
was recorded from main before the move: status code, the whole JSON body, the response headers, and every
side effect in order (the reading slot taken and given back, the pre-read account check, the free read, the
paid read, the stored scan photo/frames, the capture quality row and the free reader's shadow row with its
record). A change to any of them fails here. To re-record after an INTENDED change:
    RESOLVE_GOLDEN_WRITE=1 pytest tests/test_resolve_golden.py
"""
from __future__ import annotations

import asyncio
import base64
import copy
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app import free_first, free_number_reader, paid_picture_check, recognition, recognition_scan_frames
from app.auth import require_user
from app.recognition_speed import ScanSlotsFull

FIXTURES = Path(__file__).parent / "fixtures"
GOLDEN = FIXTURES / "resolve_golden_20261208.json"
REPLAY = json.loads((FIXTURES / "free_first_replay_20261208.json").read_text(encoding="utf-8"))["scans"]
USER_ID = "00000000-0000-4000-8000-000000000001"
PHOTO = "data:image/jpeg;base64," + base64.b64encode(bytes([255, 216, 255, 224]) + bytes(range(196))).decode()
VOLATILE = {"ms_total", "began", "elapsed_ms", "ms", "took_ms", "read_ms", "waited_ms", "timings_ms"}
# Headers the route itself decides; the server adds date/length on its own.
HEADERS = ("content-type", "retry-after", "cache-control", "x-accel-buffering", "content-encoding")


def _stable(value):
    """Drops clock readings (they differ every run); keeps every other key and value."""
    if isinstance(value, dict):
        return {k: _stable(v) for k, v in sorted(value.items()) if k not in VOLATILE}
    if isinstance(value, (list, tuple)):
        return [_stable(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return repr(type(value).__name__)


def _scenarios():
    out = []
    for i, scan in enumerate(REPLAY[:12]):
        paid = {"run": {"id": f"run-{i}", "top_catalogue_id": (scan["candidates"][0].get("catalogue_id")
                                                                 if scan["candidates"] else None)},
                "candidates": copy.deepcopy(scan["candidates"])}
        out.append({"name": f"replay-{i}-free-ready", "paid": paid, "free": scan["record"], "free_mode": "ready"})
        out.append({"name": f"replay-{i}-free-late", "paid": paid, "free": scan["record"], "free_mode": "late"})
    paid = {"run": {"id": "run-x", "top_catalogue_id": "cat1"}, "candidates": copy.deepcopy(REPLAY[0]["candidates"])}
    out += [
        {"name": "free-reader-off", "paid": paid, "free": None, "free_mode": "off"},
        {"name": "not-a-founder", "paid": paid, "free": REPLAY[0]["record"], "free_mode": "ready", "founder": False},
        {"name": "free-read-fails", "paid": paid, "free": None, "free_mode": "raises"},
        {"name": "queue-full-429", "paid": paid, "free": REPLAY[0]["record"], "free_mode": "ready", "slot": "full"},
        {"name": "not-configured-409", "paid": HTTPException(409, "Recognition vision is not configured yet"),
         "free": REPLAY[0]["record"], "free_mode": "ready"},
        {"name": "bad-photo-422", "paid": HTTPException(422, "The photo could not be read"), "free": None,
         "free_mode": "off"},
        {"name": "reader-crash-500", "paid": RuntimeError("boom"), "free": None, "free_mode": "off"},
        {"name": "missing-photo-validation", "paid": paid, "free": None, "free_mode": "off", "body": {}},
        {"name": "early-flag-on-plain-request", "paid": paid, "free": REPLAY[1]["record"], "free_mode": "ready",
         "early_flag": True},
    ]
    return out


def _run(monkeypatch, sc):
    effects: list = []
    settings = SimpleNamespace(ocr_free_first_number_picture=True, ocr_free_first_number_name=True,
                               recognition_reference_downloads_per_scan=24)
    if sc.get("early_flag"):
        settings.free_first_early_sheet_enabled = True
    monkeypatch.setattr(recognition, "get_settings", lambda: settings)
    monkeypatch.setattr(recognition, "scan_capacity", lambda s: {"per_user_max_in_flight": 2})

    @asynccontextmanager
    async def slot(key, cap):
        effects.append(["slot_take", str(key), cap])
        if sc.get("slot") == "full":
            raise ScanSlotsFull()
        try:
            yield
        finally:
            effects.append(["slot_give_back", str(key)])
    monkeypatch.setattr(recognition, "user_scan_slot", slot)

    async def paid(payload, request, user, downloads, capacity, stack, *, kept=None):
        effects.append(["paid_read", payload.image_data_url[:22], sorted(capacity)])
        await asyncio.sleep(0.05)
        if isinstance(sc["paid"], BaseException):
            raise sc["paid"]
        kept["run_id"] = sc["paid"]["run"]["id"]
        return copy.deepcopy(sc["paid"])
    monkeypatch.setattr(recognition, "_recognize_card", paid)

    async def founder(request, user, settings=None):
        effects.append(["pre_read_account_check", str(user.user_id)])
        return sc.get("founder", True)
    monkeypatch.setattr(recognition, "_founder_scanner", founder)
    monkeypatch.setattr(free_first, "wanted", lambda s: sc["free_mode"] != "off")

    async def free_read(pool, user_id, request_id, data, settings, progress=None):
        effects.append(["free_read", str(user_id), len(data)])
        if progress is not None:
            progress["reader_replied"] = True
        if sc["free_mode"] == "raises":
            raise RuntimeError("reader down")
        if sc["free_mode"] == "late":
            await asyncio.sleep(0.3)
        return copy.deepcopy(sc["free"])
    monkeypatch.setattr(free_number_reader, "free_read", free_read)
    monkeypatch.setattr(paid_picture_check, "wanted", lambda s: effects.append(["paid_picture_check_wanted"]) and False)

    def record(name):
        def keep(background_tasks, request, user, kept, *rest):
            effects.append([name, _stable(copy.deepcopy(kept)), _stable(copy.deepcopy(list(rest)))])
        return keep
    monkeypatch.setattr(recognition, "schedule_scan_photo_keep", record("scan_photo_keep"))
    monkeypatch.setattr(recognition_scan_frames, "schedule_keep", record("scan_frames_keep"))
    monkeypatch.setattr(recognition, "schedule_capture_quality", record("capture_quality"))
    monkeypatch.setattr(recognition, "schedule_free_reader_shadow", record("free_reader_shadow"))

    app = FastAPI()
    app.state.db_pool = None
    app.include_router(recognition.router)

    @app.middleware("http")
    async def request_id(request, call_next):
        request.state.request_id = "req-golden"
        return await call_next(request)
    app.dependency_overrides[require_user] = lambda: SimpleNamespace(user_id=USER_ID)
    body = sc.get("body", {"image_data_url": PHOTO})
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post("/api/v1/recognition/resolve", json=body, headers={"Accept": "application/json"})
    try:
        payload = response.json()
    except ValueError:
        payload = response.text
    return {"status": response.status_code,
            "headers": {h: response.headers.get(h) for h in HEADERS if response.headers.get(h) is not None},
            "body": _stable(payload),
            "side_effects": effects}


def test_the_plain_resolve_answer_is_exactly_what_main_gave(monkeypatch):
    got = {}
    for sc in _scenarios():
        with monkeypatch.context() as m:
            got[sc["name"]] = _run(m, sc)
    if os.environ.get("RESOLVE_GOLDEN_WRITE") == "1":
        GOLDEN.write_text(json.dumps(got, indent=1, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
        pytest.skip("golden re-recorded")
    want = json.loads(GOLDEN.read_text(encoding="utf-8"))
    assert sorted(got) == sorted(want)
    for name in want:
        assert got[name] == want[name], f"{name}: the plain /resolve answer changed"


def test_the_golden_covers_shown_first_not_shown_and_every_error():
    want = json.loads(GOLDEN.read_text(encoding="utf-8"))
    statuses = {v["status"] for v in want.values()}
    assert {200, 409, 422, 429, 500} <= statuses
    shown = [v for v in want.values() if v["status"] == 200 and (v["body"].get("free_reader") or {}).get("shown_first")]
    plain = [v for v in want.values() if v["status"] == 200 and "free_reader" not in v["body"]]
    assert shown and plain
    assert want["queue-full-429"]["headers"].get("retry-after") == "2"
    assert all(["free_reader_shadow"] == [e[0] for e in v["side_effects"] if e[0] == "free_reader_shadow"]
               for v in want.values() if v["status"] == 200)


def test_the_published_schema_of_the_plain_answer_is_as_main():
    """The route returns a stream only when asked; its documented JSON answer stays main's (response_model=dict)."""
    app = FastAPI()
    app.include_router(recognition.router)
    responses = app.openapi()["paths"]["/api/v1/recognition/resolve"]["post"]["responses"]
    assert responses["200"]["content"] == {"application/json": {"schema": {
        "additionalProperties": True, "title": "Response Recognize Card Api V1 Recognition Resolve Post", "type": "object"}}}
    assert sorted(responses) == ["200", "422"]
