"""Trained number reader on real photos (7 Dec 2026): read-only replay; pure parts and guarantees."""
from __future__ import annotations

import hashlib
import importlib.util
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
FOLDER = ROOT / "tools" / "picture_benchmark_readonly"
spec = importlib.util.spec_from_file_location("trained_strip_replay", FOLDER / "trained_strip_replay.py")
replay = importlib.util.module_from_spec(spec)
spec.loader.exec_module(replay)


def test_the_dictionary_is_paddleocrs_english_one_with_blank_and_space():
    chars = replay.characters()
    assert chars[0] == "blank" and chars[-1] == " " and len(chars) == 97
    assert chars[1:11] == list("0123456789") and "A" in chars and "-" in chars and "/" in chars


def test_ctc_decoding_merges_repeats_and_drops_blanks():
    chars = replay.characters()
    def step(c):
        row = np.zeros(len(chars)); row[chars.index(c) if c != "_" else 0] = 1; return row
    probs = np.stack([step(c) for c in "OOP__0_01--11"])
    assert replay.ctc_decode(probs, chars) == "OP001-1"


def test_resize_keeps_paddles_48_by_320_input():
    pytest.importorskip("cv2")
    out = replay.resize_norm(np.full((20, 100, 3), 255, np.uint8))
    assert out.shape == (3, 48, 320) and out[:, :, :240].max() == 1.0 and out[:, :, 240:].max() == 0.0


def test_a_detected_box_is_cropped_inside_the_band():
    image = np.zeros((50, 200, 3), np.uint8)
    crop = replay.box_crop(image, [[10.2, 5], [80.7, 5], [80.7, 30.1], [10.2, 30.1]])
    assert crop.shape[:2] == (26, 71)
    assert replay.box_crop(image, [[-5, -5], [400, -5], [400, 99], [-5, 99]]).shape[:2] == (50, 200)
    assert replay.box_crop(image, [[3, 3], [4, 3], [4, 4], [3, 4]]) is None


def test_both_readers_read_the_same_detected_lines():
    from PIL import Image
    band = Image.new("RGB", (100, 40))
    engine = lambda image: ([([[0, 0], [50, 0], [50, 20], [0, 20]], "OP1O-111", 0.8)], None)  # noqa: E731
    base, mine, ms = replay.lines_both(engine, band, lambda crop: "OP10-111")
    assert base == ["OP1O-111"] and mine == ["OP10-111"] and len(ms) == 1
    assert replay.number_text(["a", "b"], ["b", "c"]) == "a | b | c"


def test_the_model_must_match_the_recorded_bytes():
    data = b"onnx"
    replay.verify_model(data, {"sha256": hashlib.sha256(data).hexdigest(), "size_bytes": 4})
    for record in ({}, {"sha256": "0" * 64, "size_bytes": 4}, {"sha256": hashlib.sha256(data).hexdigest(), "size_bytes": 5}):
        with pytest.raises(ValueError):
            replay.verify_model(data, record)


def test_the_summary_counts_gains_losses_and_wrong_accepts_by_split():
    def row(split, base, mine, digits=1):
        r = lambda right, acc: {"snapped": right is not None, "number_right": bool(right), "accepted": acc}  # noqa: E731
        return {"split": split, "game": "ONE_PIECE_CARD_GAME", "digit_lines": digits,
                "rapidocr": r(*base), "trained": r(*mine)}
    rows = [row("held_out", (False, False), (True, True)), row("held_out", (True, True), (True, True)),
            row("held_out", (None, False), (False, True)), row("phone_test_20261207", (None, False), (None, False), 0)]
    out = replay.summary(rows, [5.0, 7.0, 9.0])
    held = out["held_out"]
    assert held["gained"] == 1 and held["lost"] == 0 and held["trained"]["wrong_accepts"] == 1
    assert held["rapidocr"]["number_wrong"] == 1 and held["trained"]["accepted_right"] == 2
    assert out["phone_test_20261207"]["no_line_with_digits"] == 1 and out["trained_ms_per_line"]["p50"] == 7.0


def test_read_only_and_reachable():
    source = (FOLDER / "trained_strip_replay.py").read_text(encoding="utf-8")
    assert "statements_are_reads(" in source and "put_job_state" not in source and "put_object" not in source
    job = (FOLDER / "picture_benchmark_readonly.py").read_text(encoding="utf-8")
    assert '== "TRAINED_STRIP_READER"' in job and "trained_strip_replay.run()" in job
