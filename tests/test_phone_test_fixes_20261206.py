"""Phone test 6 Dec 2026: three fixes found from the 34 scans.

1. A seller (non-founder) account was told to try the founder-only live pre-read, got a 403
   and stopped. Only founder accounts are now told to try it.
2. The phone's client_ms record reached the server (202) for every scan but survived in 1 of
   34: the photo-quality record, written after the answer, replaced the whole capture record.
   It now merges.
3. A 2-read lock needs every agreeing read to be exact AND rated sure by the reader: an exact
   library number can still be the wrong card (50/102 was read for a 5/12).
"""
from __future__ import annotations

import asyncio
import importlib.util
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

from app import live_pre_read as pre_read
from app import recognition
from app.recognition_capture_quality import CLIENT_TIMING_SQL, RECORD_SQL

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("ocr_reader_service_scores", ROOT / "tools/ocr_reader/ocr_reader_service.py")
service = importlib.util.module_from_spec(spec)
spec.loader.exec_module(service)
JS = (ROOT / "backend/app/static/scanner-flow.js").read_text(encoding="utf-8")


def _settings(**extra):
    return SimpleNamespace(openai_api_key="k", recognition_model="m", recognition_exact_threshold_bps=9400,
                           recognition_min_margin_bps=800, recognition_high_value_review_minor=50_000,
                           recognition_max_image_bytes=1, live_pre_read_enabled=True,
                           ocr_reader_url="http://reader", **extra)


def _status_for(monkeypatch, founder):
    class Connection:
        async def fetchval(self, sql, *args):
            assert sql == "select tcg.is_platform_admin()"
            if founder is None:
                raise RuntimeError("database down")
            return founder

    @asynccontextmanager
    async def connection(*args, **kwargs):
        yield Connection()

    monkeypatch.setattr(recognition, "get_settings", lambda: _settings())
    monkeypatch.setattr(recognition, "user_connection", connection)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=None)),
                              state=SimpleNamespace(request_id="r"))
    return asyncio.run(recognition.recognition_status(request, SimpleNamespace(user_id="u")))["scan_settings"]


def test_only_founder_accounts_are_told_to_try_the_pre_read(monkeypatch):
    assert _status_for(monkeypatch, True)["live_pre_read"] is True
    assert _status_for(monkeypatch, False)["live_pre_read"] is False      # a seller account: never asks
    assert _status_for(monkeypatch, None)["live_pre_read"] is False       # unsure: off, scanning carries on


def test_the_photo_quality_record_merges_so_client_ms_survives():
    assert "coalesce(provider_evidence->'capture_quality','{}'::jsonb) || $1::jsonb" in RECORD_SQL
    assert "jsonb_build_object('capture_quality',$1::jsonb)" not in RECORD_SQL
    # client_ms itself was already a merge; together the two writes keep each other's keys.
    assert "coalesce(provider_evidence->'capture_quality','{}'::jsonb) || jsonb_build_object('client_ms'" in CLIENT_TIMING_SQL


def test_the_reader_sends_a_confidence_for_each_line(monkeypatch):
    class Engine:
        def __call__(self, image):
            return [([[0, 0]] * 4, "OP01-080", 0.97), ([[0, 0]] * 4, "Animal", "bad")], None

    monkeypatch.setattr(service, "engine", lambda: Engine())
    from PIL import Image
    lines, scores, ms = service.read_image_scored(Image.new("RGB", (60, 20)))
    assert lines == ["OP01-080", "Animal"] and scores == [0.97, 0.0] and ms >= 0
    assert service.read_image(Image.new("RGB", (60, 20)))[0] == ["OP01-080", "Animal"]   # old shape kept
    source = (ROOT / "tools/ocr_reader/ocr_reader_service.py").read_text(encoding="utf-8")
    assert '"lines": lines, "scores": scores, "ms": ms,' in source        # recall step 3 adds "px" after these


def test_the_pre_read_confidence_is_the_lowest_over_the_number_lines():
    prefixes = {"OP01": [3]}
    assert pre_read.number_confidence(["OP01-080", "Animal Kingdom"], [0.95, 0.40], prefixes) == 0.95
    assert pre_read.number_confidence(["OP01-080", "OP01-08O"], [0.95, 0.61], prefixes) == 0.61
    assert pre_read.number_confidence(["OP01-080"], [], prefixes) is None             # an older reader
    assert pre_read.number_confidence(["Animal"], [0.99], prefixes) is None           # no number line
    assert pre_read.number_confidence(["OP01-080"], [0.9, 0.8], prefixes) is None     # mismatched lists
    route = (ROOT / "backend/app/live_pre_read.py").read_text(encoding="utf-8")
    assert '"confidence": confidence' in route


def test_the_scanner_needs_a_sure_read_for_a_two_read_lock():
    assert "const PRE_READ_EXACT_MIN_CONFIDENCE = 0.90;" in JS
    assert 'typeof data?.confidence === "number" && data.confidence >= PRE_READ_EXACT_MIN_CONFIDENCE' in JS
