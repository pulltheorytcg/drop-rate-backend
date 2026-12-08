"""Where names and numbers sit on the card (8 Dec 2026, measurement only): the pure parts."""
from __future__ import annotations

import importlib.util
from pathlib import Path

from app import free_number_reader as fr

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("name_place", ROOT / "tools/picture_benchmark_readonly/name_place.py")
np_ = importlib.util.module_from_spec(spec)
spec.loader.exec_module(np_)
rr_spec = importlib.util.spec_from_file_location("recall_replay", ROOT / "tools/picture_benchmark_readonly/recall_replay.py")
rr = importlib.util.module_from_spec(rr_spec)
rr_spec.loader.exec_module(rr)

CARD = (100.0, 200.0, 630.0, 880.0)   # left, top, width, height


def box(x_share, y_share):
    x, y = 100 + 630 * x_share, 200 + 880 * y_share
    return [[x - 10, y - 5], [x + 10, y - 5], [x + 10, y + 5], [x - 10, y + 5]]


def test_place_gives_shares_of_the_card_box():
    assert np_.place(box(0.5, 0.9), CARD) == (0.5, 0.9)
    assert np_.place(box(1.02, 1.0), CARD)[0] == 1.02


def test_inside_today_is_the_name_and_lower_bands():
    assert np_.inside_today(0.5, 0.1) and np_.inside_today(0.5, 0.9)
    assert not np_.inside_today(0.5, 0.4)            # between the bands
    assert not np_.inside_today(1.03, 0.97)          # beyond the cut's right edge


def test_name_classes():
    names = {"Son Goku"}
    assert np_.name_class([("SON GOKU", 0.3, 0.45)], names, fr.name_agrees, fr.name_key)["name_class"] == "POSITION"
    assert np_.name_class([("Son Goku", 0.3, 0.9)], names, fr.name_agrees, fr.name_key)["name_class"] == "IN_BAND"
    assert np_.name_class([("Son", 0.3, 0.9), ("Goku", 0.5, 0.9)], names, fr.name_agrees, fr.name_key)["name_class"] == "SPLIT_LINES"
    close = np_.name_class([("Son Gokv", 0.3, 0.9)], names, fr.name_agrees, fr.name_key)
    assert close["name_class"] == "COMPARISON" and close["close_ratio"] >= 0.7
    assert np_.name_class([("Energy", 0.3, 0.9)], names, fr.name_agrees, fr.name_key)["name_class"] == "NOT_READ"


def test_number_place_finds_a_number_outside_the_cut():
    found = np_.number_place([("Pikachu", 0.5, 0.1), ("58/102", 1.03, 0.98)], "58/102",
                             lambda t: [], rr.same_number, fr.bare)
    assert found["number_found"] and found["number_inside_today"] is False
    assert np_.number_place([("x", 0.5, 0.5)], "58/102", lambda t: [], rr.same_number, fr.bare)["number_found"] is False


def test_game_bands_come_from_tuning_only():
    rows = [{"split": "tuning", "game": "G", "name_class": "POSITION", "name_y": 0.45},
            {"split": "tuning", "game": "G", "name_class": "TODAY_OK", "name_y": 0.50},
            {"split": "held_out", "game": "G", "name_class": "POSITION", "name_y": 0.9}]
    assert np_.game_bands(rows) == {"G": (0.42, 0.53)}


def test_fill_texts_follow_the_production_rule():
    reply = {"reads": {"strip@0.92": {"lines": ["58/102"], "ms": 10}, "lower@0.92": {"lines": ["58/102", "Illus"], "ms": 5},
                       "name@0.92": {"lines": ["Pikachu"], "ms": 3}}}
    out = np_.fill_texts(reply, 0.92)
    assert out == {"strip_text": "58/102 | Illus", "name_text": "Pikachu", "ms": 18.0}


def test_fills_always_include_today(monkeypatch):
    monkeypatch.setenv("NAME_PLACE_FILLS", "0.92,bad,2")
    assert np_.fills() == [0.86, 0.92]


def test_summary_counts_fills_and_classes():
    def row(**over):
        r = {"split": "held_out", "photo_era": "current", "game": "DRAGON_BALL_SUPER_MASTERS", "sharp": True,
             "name_class": "POSITION", "c_today": "SILENT", "c_band": "RIGHT", "c_whole": "RIGHT",
             "number_found": True, "number_inside_today": False, "fill": {"0.86": {"ms": 100.0}, "0.92": {"ms": 120.0}},
             "c_fill_0.86": "SILENT", "c_fill_0.92": "RIGHT"}
        r.update(over)
        return r
    out = np_.summary([row(), row(name_class="TODAY_OK", c_today="RIGHT", **{"c_fill_0.86": "RIGHT"})], [0.86, 0.92], 5.0)
    held = out["held_out"]
    assert held["name_misses_by_class"] == {"POSITION": 1}
    assert held["dbs_fw_sharp_misses_by_class"] == {"DRAGON_BALL_SUPER_MASTERS:POSITION": 1}
    assert held["section_c_number_name"]["plus_game_band"] == {"right": 2, "wrong": 0}
    assert held["numbers"]["outside_today_cuts"] == 2
    assert held["fills"]["0.92"]["rights_gained_over_today"] == 1 and held["fills"]["0.92"]["ms_p50"] == 120.0
