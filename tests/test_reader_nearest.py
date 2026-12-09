"""The reader's nearest-picture search (9 Dec 2026, bench first stage): read-only, its own lane, refused while any live
read runs, bounded memory; and /v1/read answers exactly as before."""
from __future__ import annotations

import asyncio
import base64
import importlib.util
import io
import sys
import time
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
READER = ROOT / "tools" / "ocr_reader"
sys.path.insert(0, str(READER))
spec = importlib.util.spec_from_file_location("ocr_reader_service_nearest", READER / "ocr_reader_service.py")
service = importlib.util.module_from_spec(spec)
spec.loader.exec_module(service)
import feature_cache  # noqa: E402
import nearest  # noqa: E402
import picture_pick  # noqa: E402

KEY = "test-reader-key-that-is-long-enough-0123456789"


def unit(i, n=384):
    v = np.zeros(n, np.float32)
    v[i % n] = 1.0
    return v


def photo_b64(colour=(200, 40, 40)):
    buffer = io.BytesIO()
    Image.new("RGB", (300, 420), colour).save(buffer, "JPEG")
    return base64.b64encode(buffer.getvalue()).decode()


def test_galleries_rank_by_cosine_count_missing_and_cap_memory():
    stored = {f"https://x/{i}.png": unit(i) for i in range(10)}
    g = nearest.Galleries(lambda url: stored.get(url))
    assert g.start("BAD name", ["https://x/1.png"], run_in_thread=False)[0] == 400
    status, payload = g.start("ONE_PIECE_CARD_GAME", list(stored) + ["https://x/missing.png", "http://insecure"],
                              run_in_thread=False)
    assert status == 202 and payload["accepted"] == 11
    assert g.status()["ONE_PIECE_CARD_GAME"]["state"] == "READY"
    assert g.status()["ONE_PIECE_CARD_GAME"]["rows"] == 10 and g.status()["ONE_PIECE_CARD_GAME"]["missing"] == 1
    query = unit(3) * 0.9 + unit(7) * 0.1
    status, out = g.nearest("ONE_PIECE_CARD_GAME", query / np.linalg.norm(query), 2)
    assert status == 200 and [n["url"] for n in out["nearest"]] == ["https://x/3.png", "https://x/7.png"]
    assert g.nearest("POKEMON_TCG", query, 5)[0] == 404
    small = nearest.Galleries(lambda url: unit(0))
    old = nearest.MAX_ROWS
    try:
        nearest.MAX_ROWS = 3
        assert small.start("A", [f"https://y/{i}" for i in range(4)], run_in_thread=False)[1]["error"] == "TOO_MANY_ROWS"
    finally:
        nearest.MAX_ROWS = old


def test_the_build_waits_while_a_live_read_runs():
    busy = {"on": True}
    g = nearest.Galleries(lambda url: unit(1), busy=lambda: busy["on"])
    g.start("A", ["https://z/1"])
    time.sleep(0.2)
    assert g.status()["A"]["state"] == "BUILDING", "no work while a live read runs"
    busy["on"] = False
    g.thread.join(timeout=2)
    assert g.status()["A"]["state"] == "READY"


def test_nearest_lane_stands_aside_for_any_live_read():
    async def scenario():
        lanes = service.Lanes()
        assert not service.live_busy(lanes)
        await lanes.slots["scan"].acquire()
        held = service.live_busy(lanes)
        lanes.slots["scan"].release()
        await lanes.slots["nearest"].acquire()
        nearest_only = service.live_busy(lanes)
        lanes.slots["nearest"].release()
        return held, nearest_only
    held, nearest_only = asyncio.run(scenario())
    assert held is True and nearest_only is False
    assert service.LANES["nearest"][0] == 1 and "nearest" not in service.LIVE_LANES


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setenv("OCR_READER_SECRET", KEY)
    monkeypatch.setattr(service, "engine", lambda: object())
    monkeypatch.setattr(service, "read_image_scored", lambda band, det=None: (["OP01-001", "Roronoa Zoro"], [0.98, 0.91], 5.0))
    stored = {f"https://lib/{i}.png": unit(i) for i in range(50)}
    monkeypatch.setattr(feature_cache, "store", lambda: object())
    monkeypatch.setattr(nearest, "store_loader", lambda store: (lambda url: stored.get(url)))
    monkeypatch.setattr(picture_pick, "embedder", lambda: ("session", "input"))
    monkeypatch.setattr(picture_pick, "embed", lambda image, model=None: unit(12))
    with TestClient(service.build_app()) as client:
        yield client, stored


def _read(client):
    response = client.post("/v1/read", headers={"X-OCR-Reader-Key": KEY},
                           json={"image_b64": photo_b64(), "cuts": [{"name": "strip", "fill": 0.86}, {"name": "name"}]})
    body = response.json()
    for key in ("ms", "lane_wait_ms", "lane_work_ms"):
        body.pop(key, None)
    return response.status_code, body


def test_read_answers_exactly_as_before_while_nearest_is_used(app):
    client, stored = app
    before = _read(client)
    assert before[0] == 200 and before[1]["lane"] == "scan"
    assert client.post("/v1/features/index", json={"name": "ONE_PIECE_CARD_GAME", "urls": list(stored)}).status_code == 401
    started = client.post("/v1/features/index", headers={"X-OCR-Reader-Key": KEY},
                          json={"name": "ONE_PIECE_CARD_GAME", "urls": list(stored)})
    assert started.status_code == 202
    for _ in range(100):
        state = client.get("/v1/features/index", headers={"X-OCR-Reader-Key": KEY}).json()["indexes"]["ONE_PIECE_CARD_GAME"]
        if state["state"] == "READY":
            break
        time.sleep(0.02)
    assert state["rows"] == 50
    near = client.post("/v1/features/nearest", headers={"X-OCR-Reader-Key": KEY},
                       json={"index": "ONE_PIECE_CARD_GAME", "image_b64": photo_b64(), "k": 5})
    body = near.json()
    assert near.status_code == 200 and body["nearest"][0]["url"] == "https://lib/12.png" and body["lane"] == "nearest"
    assert "embed_ms" in body and "search_ms" in body
    assert client.post("/v1/features/nearest", json={"index": "ONE_PIECE_CARD_GAME", "image_b64": photo_b64()}).status_code == 401
    after = _read(client)
    assert after == before, "a scan read is unchanged by the nearest search"
