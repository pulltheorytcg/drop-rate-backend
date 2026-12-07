"""One Piece numbers never found (7 Dec 2026): read-only measurement of RapidOCR's settings."""
from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FOLDER = ROOT / "tools" / "picture_benchmark_readonly"
spec = importlib.util.spec_from_file_location("op_detection", FOLDER / "op_detection.py")
op = importlib.util.module_from_spec(spec)
spec.loader.exec_module(op)


def test_today_is_the_first_setup_and_each_changes_named_rapidocr_settings():
    assert op.SETUPS["now"] == ({}, False)
    allowed = {"text_score", "det_limit_side_len", "max_side_len", "det_thresh", "det_box_thresh"}
    assert all(set(extra) <= allowed for extra, _ in op.SETUPS.values())
    assert op.engine_options({"det_limit_side_len": 960, "det_limit_type": "max"}, {"det_limit_side_len": 1600}) == {
        "det_limit_side_len": 1600, "det_limit_type": "max"}


def test_the_true_number_seen_anywhere_in_the_text():
    assert op.number_seen(["COUNTER +1000", "OP12-118"], "OP12-118")
    assert op.number_seen(["OP12-", "118"], "OP12-118")                 # split over two lines
    assert op.number_seen(["0P1O-111"], "OP10-111")                     # O and 0 confusions do not hide it
    assert not op.number_seen(["OP12-113"], "OP12-118") and not op.number_seen([], "OP12-118")
    assert op.number_seen(["58/102"], "058/102") is False                # padding differs: not the same text


def test_the_corner_crop():
    from PIL import Image

    class Service:
        @staticmethod
        def card_box(size, fill):
            return 0.0, 0.0, float(size[0]), float(size[1])
    out = op.corner(Service, Image.new("RGB", (100, 200)), 0.86)
    assert out.size == (round(55 * 2.5), round((200 - 168) * 2.5))          # right 55%, bottom 16% (photo edge)


def test_the_summary_by_setup_split_and_game_and_one_piece_pixels():
    def scan(split, game, seen_now, seen_all, h):
        mk = lambda seen, right: {"seen": seen, "right": right, "snapped": right, "accepted": right, "ms": 100.0}  # noqa: E731
        return {"split": split, "game": game, "strip_h": h, "photo_px": [h * 10, h * 20],
                "setups": {n: mk(seen_all if n != "now" else seen_now, seen_all if n != "now" else seen_now) for n in op.SETUPS}}
    rows = [scan("held_out", "ONE_PIECE_CARD_GAME", False, True, 60), scan("held_out", "ONE_PIECE_CARD_GAME", False, False, 40),
            scan("phone_test_20261207", "POKEMON_TCG", True, True, 80)]
    out = op.summary(rows)
    assert out["held_out"]["now"]["number_seen"] == 0 and out["held_out"]["all"]["number_seen"] == 1
    assert out["held_out"]["by_game"]["ONE_PIECE_CARD_GAME"]["all"]["right"] == 1
    never = out["one_piece_pixels"]["never_seen"]
    assert never["scans"] == 1 and never["strip_h_p50"] == 40 and never["photo_long_p50"] == 800
    assert out["one_piece_pixels"]["misses"] == [{"photo_px": [400, 800], "strip_h": 40, "split": "held_out"}]


def test_read_only_and_reachable():
    source = (FOLDER / "op_detection.py").read_text(encoding="utf-8")
    assert "statements_are_reads(" in source and "put_job_state" not in source and "insert " not in source.lower()
    job = (FOLDER / "picture_benchmark_readonly.py").read_text(encoding="utf-8")
    assert '== "OP_DETECTION"' in job and "op_detection.run()" in job
