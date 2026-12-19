"""The trained number reader as an extra read in the R7c shadow (19 Dec 2026; TCG_R7C_TRAINED_STRIP, off).

Reader side (tools/ocr_reader/trained_strip.py and the "trained" cut option): nothing loads without a model path AND
its SHA-256; a missing file, wrong checksum or ONNX error leaves it unloaded and a read that asks for it still returns
the stock lines with "trained_error"; asked for, its lines come back beside the stock lines for the SAME boxes.
API side (r7c_shadow): off, the shadow is exactly R7c v2 (same cuts, same version); on, the trained read is added as
text, two reads with different clean numbers make it silent (READS_DISAGREE), a reader without the model makes no
difference to the decision, and no read text is stored."""
from __future__ import annotations

import base64
import dataclasses
import hashlib
import importlib.util
import io
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image

from app import r7c_shadow
from tests.test_r7c_shadow import KEY, OP, SILENT_LIVE, go, world  # noqa: F401 - the shared fake world fixture

ROOT = Path(__file__).resolve().parents[1]
READER = ROOT / "tools" / "ocr_reader"
sys.path.insert(0, str(READER))
spec = importlib.util.spec_from_file_location("ocr_reader_service_trained", READER / "ocr_reader_service.py")
service = importlib.util.module_from_spec(spec)
spec.loader.exec_module(service)
trained_strip = service.trained_strip


class FakeSession:
    """An ONNX-like session whose output spells ``text`` with greedy-CTC frames (blank between repeats)."""

    def __init__(self, text: str, fail: bool = False):
        self.text, self.fail, self.calls = text, fail, 0

    def get_inputs(self):
        return [SimpleNamespace(name="x")]

    def run(self, _outputs, feeds):
        self.calls += 1
        if self.fail:
            raise RuntimeError("onnx")
        assert feeds["x"].shape == (1, 3, 48, 320)
        chars = trained_strip.characters()
        frames = []
        for ch in self.text:
            frames += [chars.index(ch), 0]
        probs = np.zeros((1, max(1, len(frames)), len(chars)), np.float32)
        for t, index in enumerate(frames):
            probs[0, t, index] = 1.0
        return [probs]


@pytest.fixture(autouse=True)
def fresh():
    trained_strip.reset()
    yield
    trained_strip.reset()


def model_file(tmp_path, data=b"onnx-bytes"):
    path = tmp_path / "strip.onnx"
    path.write_bytes(data)
    return str(path), hashlib.sha256(data).hexdigest()


# --- Reader: loading fails closed -------------------------------------------------------------------------------------

def test_nothing_loads_without_configuration(monkeypatch):
    monkeypatch.delenv("OCR_TRAINED_STRIP_MODEL", raising=False)
    assert trained_strip.load() == {"loaded": False, "error": "NOT_CONFIGURED", "sha256": None}
    assert trained_strip.lines_for(np.zeros((10, 10, 3), np.uint8), []) == (None, "NOT_CONFIGURED")


@pytest.mark.parametrize("case,error", [("missing", "TRAINED_MODEL_MISSING"), ("checksum", "TRAINED_MODEL_CHECKSUM"),
                                        ("no_sha", "TRAINED_SHA256_MISSING"), ("empty", "TRAINED_MODEL_SIZE"),
                                        ("onnx", "TRAINED_LOAD_RuntimeError")])
def test_a_bad_model_is_never_loaded(tmp_path, case, error):
    path, sha = model_file(tmp_path, b"" if case == "empty" else b"onnx-bytes")
    if case == "missing":
        path = str(tmp_path / "absent.onnx")
    if case == "checksum":
        sha = "0" * 64
    if case == "no_sha":
        sha = ""

    def factory(data):
        if case == "onnx":
            raise RuntimeError("bad graph")
        return FakeSession("OP06-007")
    state = trained_strip.load(path, sha, session_factory=factory)
    assert state["loaded"] is False and state["error"] == error


def test_a_verified_model_reads_each_detected_box_and_a_retry_does_not_reload(tmp_path):
    pytest.importorskip("cv2")   # the reader image has it (requirements-ocr-reader.txt)
    path, sha = model_file(tmp_path)
    loads = []

    def factory(data):
        loads.append(data)
        return FakeSession("OP06-007")
    assert trained_strip.load(path, sha, session_factory=factory)["loaded"] is True
    assert trained_strip.load(path, sha, session_factory=factory)["loaded"] is True and len(loads) == 1
    image = np.full((60, 200, 3), 255, np.uint8)
    boxes = [([[5, 5], [150, 5], [150, 40], [5, 40]], "0P06-0O7", 0.9), ([[1, 1], [1, 1], [1, 1], [1, 1]], "x", 0.1)]
    lines, error = trained_strip.lines_for(image, boxes)
    assert error is None and lines == ["OP06-007", ""], "a degenerate box reads as empty so the lists stay aligned"


def test_an_inference_error_returns_the_reason_not_an_exception(tmp_path):
    pytest.importorskip("cv2")   # the reader image has it (requirements-ocr-reader.txt)
    path, sha = model_file(tmp_path)
    trained_strip.load(path, sha, session_factory=lambda data: FakeSession("1", fail=True))
    lines, error = trained_strip.lines_for(np.full((60, 200, 3), 255, np.uint8),
                                           [([[5, 5], [150, 5], [150, 40], [5, 40]], "x", 0.9)])
    assert lines is None and error == "TRAINED_READ_RuntimeError"


# --- Reader: the "trained" cut option -----------------------------------------------------------------------------

def photo():
    image = Image.new("RGB", (300, 420), (250, 250, 250))
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return base64.b64encode(buffer.getvalue()).decode()


@pytest.fixture
def stock_engine(monkeypatch):
    box = [[5, 5], [150, 5], [150, 40], [5, 40]]
    monkeypatch.setattr(service, "engine_for", lambda det=None: (lambda rgb: ([(box, "0P06-0O7", 0.8)], None)))


@pytest.mark.parametrize("cut", [{"name": "name", "fill": 0.86, "trained": True},
                                 {"name": "strip", "fill": 0.86, "trained": "yes"}])
def test_the_option_is_strict(cut):
    with pytest.raises(ValueError, match="BAD_CUT"):
        service.parse_extras([cut])


def test_asked_with_no_model_the_stock_read_is_unchanged(stock_engine):
    status, body = service.handle_read({"image_b64": photo(), "cuts": [{"name": "strip", "fill": 0.86, "trained": True}]},
                                       KEY, KEY)
    read = body["reads"]["strip@0.86"]
    assert status == 200 and read["lines"] == ["0P06-0O7"] and read["trained_error"] == "NOT_CONFIGURED"
    assert "trained_lines" not in read


def test_asked_with_the_model_both_readings_come_back(stock_engine, tmp_path):
    pytest.importorskip("cv2")   # the reader image has it (requirements-ocr-reader.txt)
    path, sha = model_file(tmp_path)
    trained_strip.load(path, sha, session_factory=lambda data: FakeSession("OP06-007"))
    status, body = service.handle_read({"image_b64": photo(), "cuts": [
        {"name": "strip", "fill": 0.86, "trained": True}, {"name": "name", "fill": 0.86}]}, KEY, KEY)
    assert status == 200
    assert body["reads"]["strip@0.86"]["lines"] == ["0P06-0O7"]
    assert body["reads"]["strip@0.86"]["trained_lines"] == ["OP06-007"]
    assert "trained_lines" not in body["reads"]["name@0.86"], "only a cut that asks is read twice"


def test_not_asked_nothing_changes(stock_engine, tmp_path):
    path, sha = model_file(tmp_path)
    session = FakeSession("OP06-007")
    trained_strip.load(path, sha, session_factory=lambda data: session)
    _, body = service.handle_read({"image_b64": photo(), "cuts": [{"name": "strip", "fill": 0.86}]}, KEY, KEY)
    assert set(body["reads"]["strip@0.86"]) == {"lines", "scores", "ms", "px"} and session.calls == 0


# --- API: the shadow ------------------------------------------------------------------------------------------------

def test_off_by_default():
    from app.settings import Settings
    assert {f.name: f.default for f in dataclasses.fields(Settings)}["r7c_trained_strip_enabled"] is False
    assert 'r7c_trained_strip_enabled=_failsafe_boolean("TCG_R7C_TRAINED_STRIP", False)' in \
        (ROOT / "backend/app/settings.py").read_text(encoding="utf-8")


def test_the_text_rule():
    reply = {"reads": {"strip@0.86": {"trained_lines": ["OP06-007", ""]}, "lower@0.86": {"trained_lines": ["OP06-007", "Kyros"]}}}
    assert r7c_shadow.trained_text(reply) == ("OP06-007 | Kyros", None)
    assert r7c_shadow.trained_text({"reads": {"strip@0.86": {"trained_error": "NOT_CONFIGURED"}}}) == (None, "NOT_CONFIGURED")
    assert r7c_shadow.trained_text({}) == (None, "TRAINED_NOT_RETURNED")
    text, note = r7c_shadow.with_trained("Kyros | 0P06-0O7", "OP06-007")
    assert note["used"] and note["added"] and text.endswith("| OP06-007")
    text, note = r7c_shadow.with_trained("OP06-007", "OP06-012")
    assert note["disagree"] and not note["used"] and text == "OP06-007"
    text, note = r7c_shadow.with_trained("OP06-007", None)
    assert text == "OP06-007" and note["used"] is False


def on(monkeypatch):
    monkeypatch.setattr(r7c_shadow, "get_settings", lambda: SimpleNamespace(
        r7c_shadow_enabled=True, r7c_trained_strip_enabled=True, ocr_shadow_enabled=True,
        ocr_reader_url="http://reader", ocr_reader_secret=KEY))


def test_off_the_shadow_is_exactly_r7c_v2(world):
    out, = go(world, SILENT_LIVE)
    assert out["version"] == "r7c-v2" and "trained" not in out
    assert world.calls[0][1]["cuts"] == [{"name": "card", "fill": 0.86, "det": 2000}]


def test_on_the_number_cuts_ask_for_the_trained_read_and_fill_a_silence(world, monkeypatch):
    on(monkeypatch)
    world.reads["strip@0.86"] = {"lines": ["0P06-0O7"], "trained_lines": ["OP06-007"]}
    world.reads["lower@0.86"] = {"lines": [], "trained_lines": []}
    world.reads["card@0.86@det2000"] = {"lines": ["KYROS"]}
    record = {"would_accept": False, "_texts": {"strip": "0P06-0O7", "name": "Kyros"}}
    out, = go(world, record)
    cuts = world.calls[0][1]["cuts"]
    assert [c["name"] for c in cuts] == ["strip", "name", "lower", "card"]
    assert [c.get("trained") for c in cuts] == [True, None, True, None]
    assert out["version"] == "r7c-v2+t1" and out["trained"]["used"] and out["trained"]["numbers"] == ["OP06-7"]
    assert out["by"] == "r7c" and out["number"] == "OP06-007"
    assert "0P06-0O7" not in str(out) and "KYROS" not in str(out), "no read text is stored"


def test_on_two_reads_that_disagree_are_silent(world, monkeypatch):
    on(monkeypatch)
    world.reads["strip@0.86"] = {"lines": ["OP06-007"], "trained_lines": ["OP06-012"]}
    out, = go(world, SILENT_LIVE)
    assert out["by"] is None and out["reason"] == "READS_DISAGREE" and out["trained"]["disagree"] is True


def test_on_a_reader_without_the_model_decides_as_v2(world, monkeypatch):
    base, = go(world, SILENT_LIVE)
    world.writes.clear(), world.calls.clear()
    on(monkeypatch)
    world.reads["strip@0.86"] = {"lines": ["OP06-007"], "trained_error": "NOT_CONFIGURED"}
    out, = go(world, SILENT_LIVE)
    assert out["trained"]["error"] == "NOT_CONFIGURED" and out["trained"]["used"] is False
    assert (out["by"], out["number"], out["answer"]) == (base["by"], base["number"], base["answer"])


def test_on_a_busy_reader_is_still_a_recorded_silence(world, monkeypatch):
    on(monkeypatch)
    world.reader_status["read"] = 503
    out, = go(world, SILENT_LIVE)
    assert out["reason"] == "READER_BUSY" and out["version"] == "r7c-v2+t1"


# --- The founders' health card counts the trained read separately -----------------------------------------------

def test_the_health_card_splits_versions_and_counts_number_reads():
    from datetime import datetime, timezone
    from app import r7c_health
    base = {"feedback_outcome": "CONFIRMED_TOP", "label_provenance": "OUR_MODEL_SUGGESTION", "assist_provider": None,
            "confirmed_number": "OP06-007", "confirmed_name": "Kyros", "confirmed_game": OP,
            "created_at": datetime(2026, 12, 20, tzinfo=timezone.utc)}
    rows = [
        {**base, "run_id": "a", "shadow": {"version": "r7c-v2", "by": "r7c", "answer": {"number": "OP06-007", "name": "Kyros"}}},
        {**base, "run_id": "b", "shadow": {"version": "r7c-v2+t1", "by": "r7c", "answer": {"number": "OP06-007", "name": "Kyros"},
                                           "trained": {"stock_numbers": [], "numbers": ["OP06-7"], "used": True}}},
        {**base, "run_id": "c", "shadow": {"version": "r7c-v2+t1", "by": None, "reason": "READS_DISAGREE",
                                           "trained": {"stock_numbers": ["OP06-7"], "numbers": ["OP06-12"], "disagree": True}}},
        {**base, "run_id": "d", "shadow": {"version": "r7c-v2+t1", "by": None, "reason": "R7C_SILENT",
                                           "trained": {"stock_numbers": [], "error": "NOT_CONFIGURED", "used": False}}},
    ]
    out = r7c_health.report(rows)
    assert out["by_version"]["r7c-v2"]["answered"] == 1 and out["by_version"]["r7c-v2+t1"]["answered"] == 1
    assert out["trained_number_reads"] == {"confirmed_scans": 3, "model_loaded_on": 2, "stock_number_right": 1,
                                           "trained_number_right": 1, "gained": 1, "lost": 1,
                                           "trained_wrong_number": 1, "reads_disagreed": 1}
    assert out["silent"] == {"READS_DISAGREE": 1, "R7C_SILENT": 1}
