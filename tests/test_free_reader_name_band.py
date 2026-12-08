"""The late name read where a game prints its name (8 Dec 2026, NAME_PLACE replay): off by default."""
from __future__ import annotations

import asyncio
import base64
import importlib.util
import io
import logging
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import free_first
from app import free_number_reader as fr
from app.settings import Settings
from test_capture_stage_one import base_env

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("ocr_reader_service", ROOT / "tools" / "ocr_reader" / "ocr_reader_service.py")
service = importlib.util.module_from_spec(spec)
spec.loader.exec_module(service)

PREFIXES = {"BT18": [3], "FB01": [3], "OP05": [3]}
KEY = "k" * 40


def test_the_game_comes_from_an_unshared_set_prefix():
    assert fr.game_of_number("FB01-123") == "DRAGON_BALL_SUPER_FUSION_WORLD"
    assert fr.game_of_number("fs03-04") == "DRAGON_BALL_SUPER_FUSION_WORLD"
    assert fr.game_of_number("BT18-043") == "DRAGON_BALL_SUPER_MASTERS"
    assert fr.game_of_number("EX19-07") == "DRAGON_BALL_SUPER_MASTERS"
    for shared_or_other in ("P-040", "ST01-001", "EB01-061", "OP05-119", "58/102", "", None):
        assert fr.game_of_number(shared_or_other) is None


def test_the_late_body_is_one_name_cut_at_the_band():
    body = fr.name_band_body(b"img", "DRAGON_BALL_SUPER_FUSION_WORLD")
    assert body["cuts"] == [{"name": "name", "fill": fr.STRIP_FILL, "band": [0.526, 0.885]}] and body["lane"] == "late"
    assert fr.name_band_body(b"img", "DRAGON_BALL_SUPER_MASTERS", "2000")["cuts"][0]["det"] == 2000


def silent_record(name_text="BATTLE"):
    candidates = {"BT18-043": {"Mijorin, North Galaxy Warrior"}, "BT18-044": {"Son Goku"}}
    record = fr.shadow_record(strip_text="BT18-043UC", name_text=name_text, prefixes=PREFIXES, candidates=candidates,
                              paid_number=None, ms_ocr=None, ms_total=0.0)
    return record, candidates


def test_the_name_read_late_accepts_the_same_number_only():
    record, candidates = silent_record()
    assert record["snapped_number"] == "BT18-043" and not record["would_accept"]
    common = dict(prefixes=PREFIXES, candidates=candidates, strip_text="BT18-043UC", name_text="BATTLE")
    out = fr.with_name_band(record, "Mijorin North Galaxy Warrior", **common)
    assert out["would_accept"] and out["accepted_by"] == "NAME_BAND" and out["silence_cause"] is None
    assert not fr.with_name_band(record, "Son Goku", **common)["would_accept"]       # another card's name
    assert not fr.with_name_band(record, "", **common)["would_accept"]


def run_band(settings, record, candidates, post):
    return asyncio.run(fr.add_name_band(record, b"img", settings, prefixes=PREFIXES, candidates=candidates,
                                        strip_text="BT18-043UC", name_text="BATTLE", post=post))


def test_off_by_default_and_only_on_silent_scans_of_a_known_game():
    record, candidates = silent_record()
    calls = []

    async def post(body, settings):
        calls.append(body)
        return {"reads": {"name@0.86@0.027-0.176": {"lines": ["Mijorin North Galaxy Warrior"]}}}
    assert run_band(SimpleNamespace(), record, candidates, post) == record and calls == []
    on = SimpleNamespace(free_reader_name_band_enabled=True, free_reader_name_band_det="960")
    out = run_band(on, record, candidates, post)
    assert out["accepted_by"] == "NAME_BAND" and out["name_band_game"] == "DRAGON_BALL_SUPER_MASTERS"
    assert calls[0]["cuts"] == [{"name": "name", "fill": 0.86, "band": [0.027, 0.176]}] and out["ms_name_band"] >= 0
    accepted = {**record, "would_accept": True}
    assert run_band(on, accepted, candidates, post) == accepted and len(calls) == 1
    op = {**record, "snapped_number": "OP05-119"}
    assert run_band(on, op, candidates, post) == op and len(calls) == 1


def test_a_failed_late_read_is_recorded_and_changes_nothing_else():
    record, candidates = silent_record()

    async def post(body, settings):
        raise RuntimeError("READER_HTTP_503")
    out = run_band(SimpleNamespace(free_reader_name_band_enabled=True), record, candidates, post)
    assert out["name_band_error"] == "READER_HTTP_503" and not out["would_accept"]


def test_a_name_band_answer_is_shown_under_the_number_name_branch():
    assert free_first.BRANCH_SETTING["NAME_BAND"] == "ocr_free_first_number_name"
    record = {"snapped_number": "BT18-043", "accepted_by": "NAME_BAND", "name_text": "BATTLE", "strip_text": "BT18-043UC",
              "name_band_text": "Mijorin North Galaxy Warrior"}
    pick = {"id": "a", "rank": 1, "candidate_snapshot": {"card_number": "BT18-043", "name": "Mijorin, North Galaxy Warrior"}}
    other = {"id": "b", "rank": 2, "candidate_snapshot": {"card_number": "BT18-044", "name": "Son Goku"}}
    assert free_first.choose(record, [other, pick]) is pick


def test_settings_default_off_and_a_bad_detector_falls_back(monkeypatch, caplog):
    base_env(monkeypatch)
    for name in ("TCG_FREE_READER_NAME_BAND_ENABLED", "TCG_FREE_READER_NAME_BAND_DET"):
        monkeypatch.delenv(name, raising=False)
    loaded = Settings.from_env()
    assert loaded.free_reader_name_band_enabled is False and loaded.free_reader_name_band_det == "960"
    monkeypatch.setenv("TCG_FREE_READER_NAME_BAND_ENABLED", "true")
    monkeypatch.setenv("TCG_FREE_READER_NAME_BAND_DET", "2000")
    loaded = Settings.from_env()
    assert loaded.free_reader_name_band_enabled is True and loaded.free_reader_name_band_det == "2000"
    monkeypatch.setenv("TCG_FREE_READER_NAME_BAND_ENABLED", "ture")
    monkeypatch.setenv("TCG_FREE_READER_NAME_BAND_DET", "4096")
    with caplog.at_level(logging.WARNING):
        loaded = Settings.from_env()
    assert loaded.free_reader_name_band_enabled is False and loaded.free_reader_name_band_det == "960"
    assert sum("SETTING_INVALID_FALLBACK" in r.getMessage() for r in caplog.records) == 2


def test_the_reader_accepts_a_band_and_detector_on_the_name_cut_only():
    assert service.parse_extras([{"name": "strip", "fill": 0.86}]) == [{"band": None, "det": None}]
    assert service.parse_extras([{"name": "name", "fill": 0.86, "band": [0.5, 0.9], "det": 2000}]) == [
        {"band": (0.5, 0.9), "det": 2000}]
    for bad in ({"name": "strip", "band": [0.5, 0.9]}, {"name": "name", "band": [0.9, 0.5]},
                {"name": "name", "band": [0.5]}, {"name": "name", "band": [-0.5, 0.2]},
                {"name": "name", "det": 4096}, {"name": "name", "det": True}):
        with pytest.raises(ValueError):
            service.parse_extras([bad])
    assert service.read_key("name", 0.86) == "name@0.86"
    assert service.read_key("name", 0.86, (0.526, 0.885), 2000) == "name@0.86@0.526-0.885@det2000"


def test_the_band_cut_is_the_asked_height_of_the_card():
    from PIL import Image
    photo = Image.new("RGB", (630, 880))
    plain = service.cut(photo, "name", 1.0)
    band = service.cut(photo, "name", 1.0, (0.5, 0.9))
    assert plain.size == (630, 176) and band.size == (630, 352)


def test_handle_read_reads_the_banded_cut_with_its_detector(monkeypatch):
    from PIL import Image
    seen = []

    def fake_read(image, det=None):
        seen.append((image.size, det))
        return ["Mijorin"], [0.9], 1.0
    monkeypatch.setattr(service, "read_image_scored", fake_read)
    buffer = io.BytesIO()
    Image.new("RGB", (630, 880), "white").save(buffer, "JPEG")
    body = {"image_b64": base64.b64encode(buffer.getvalue()).decode("ascii"),
            "cuts": [{"name": "name", "fill": 1.0, "band": [0.5, 0.9], "det": 2000}]}
    status, reply = service.handle_read(body, KEY, KEY)
    assert status == 200 and list(reply["reads"]) == ["name@1.0@0.5-0.9@det2000"] and seen[0][1] == 2000
    status, reply = service.handle_read({**body, "cuts": [{"name": "strip", "fill": 1.0, "band": [0.5, 0.9]}]}, KEY, KEY)
    assert status == 400 and reply["error"] == "BAD_CUT"


def test_the_ci_gate_replays_the_late_name_read():
    import test_free_reader_gate as gate_test
    scan = {"strip_text": "BT18-043UC", "name_text": "BATTLE", "truth_number": "BT18-043", "expected": {"right": True},
            "library": {"BT18-043": ["Mijorin, North Galaxy Warrior"], "BT18-044": ["Son Goku"]},
            "name_band_text": "Mijorin North Galaxy Warrior"}
    fixture = {"prefixes": PREFIXES, "scans": [scan]}
    assert gate_test.gate(fixture) == {"right": 1, "wrong": [], "lost": []}
    without = {**fixture, "scans": [{k: v for k, v in scan.items() if k != "name_band_text"}]}
    assert gate_test.gate(without)["lost"] == ["BT18-043"]


def test_whole_mode_reads_the_whole_photo_with_the_larger_detector():
    body = fr.name_band_body(b"img", "DRAGON_BALL_SUPER_MASTERS", "960", "whole")
    assert body["cuts"] == [{"name": "photo", "fill": fr.STRIP_FILL, "det": 2000}]
    assert service.parse_extras([{"name": "photo", "fill": 0.86, "det": 2000}]) == [{"band": None, "det": 2000}]
    with pytest.raises(ValueError):
        service.parse_extras([{"name": "photo", "fill": 0.86, "band": [0.1, 0.2]}])
    assert service.read_key("photo", 0.86, None, 2000) == "photo@det2000" and service.read_key("photo", 0.86) == "photo"


def test_whole_mode_end_to_end_keeps_the_named_line_first():
    record, candidates = silent_record()
    bodies = []

    async def post(body, settings):
        bodies.append(body)
        lines = ["When this card is played, draw 1 card"] * 6 + ["Mijorin North Galaxy Warrior"]
        return {"reads": {"photo@det2000": {"lines": lines}}}
    on = SimpleNamespace(free_reader_name_band_enabled=True, free_reader_name_band_mode="whole")
    out = run_band(on, record, candidates, post)
    assert bodies[0]["cuts"][0]["name"] == "photo" and out["accepted_by"] == "NAME_BAND"
    assert out["name_band_text"].startswith("Mijorin North Galaxy Warrior")


def test_mode_setting_defaults_to_band_and_falls_back(monkeypatch):
    base_env(monkeypatch)
    monkeypatch.delenv("TCG_FREE_READER_NAME_BAND_MODE", raising=False)
    assert Settings.from_env().free_reader_name_band_mode == "band"
    monkeypatch.setenv("TCG_FREE_READER_NAME_BAND_MODE", "whole")
    assert Settings.from_env().free_reader_name_band_mode == "whole"
    monkeypatch.setenv("TCG_FREE_READER_NAME_BAND_MODE", "everything")
    assert Settings.from_env().free_reader_name_band_mode == "band"


def test_late_reads_have_their_own_one_slot_lane_and_are_abandoned_when_nobody_waits():
    assert service.lane_of({"lane": "late"}) == "late" and service.LANES["late"][0] == 1
    assert fr.name_band_body(b"img", "DRAGON_BALL_SUPER_MASTERS", "960", "whole")["lane"] == "late"
    source = (ROOT / "tools/ocr_reader/ocr_reader_service.py").read_text(encoding="utf-8")
    assert "gone=request.is_disconnected" in source
    ran = []

    def work(*_args):
        ran.append(1)
        return 200, {"reads": {}}

    async def scenario():
        lanes = service.Lanes({"late": (1, 0.05)})

        async def hung_up():
            return True

        async def waiting():
            return False
        gone = await lanes.run("late", work, gone=hung_up)
        done = await lanes.run("late", work, gone=waiting)
        return gone, done
    gone, done = asyncio.run(scenario())
    assert gone == (499, {"error": "CLIENT_GONE", "lane": "late"}) and done[0] == 200 and ran == [1]
    assert service.stats()["abandoned"] >= 1


def test_a_second_late_read_is_refused_while_one_runs():
    import time

    def slow(*_args):
        time.sleep(0.3)
        return 200, {"reads": {}}

    async def scenario():
        lanes = service.Lanes({"late": (1, 0.05)})
        return await asyncio.gather(lanes.run("late", slow), lanes.run("late", slow))
    statuses = sorted(status for status, _ in asyncio.run(scenario()))
    assert statuses == [200, 503]


def test_only_the_live_read_takes_the_late_name_read():
    source = (ROOT / "backend/app/free_number_reader.py").read_text(encoding="utf-8")
    shadow = source.split("async def run_shadow(")[1]
    assert "late_name_read=False" in shadow
    assert "progress: dict[str, Any] | None = None, late_name_read: bool = True)" in source
    assert re.search(r"if late_name_read:\s+record = await add_name_band\(", source)
