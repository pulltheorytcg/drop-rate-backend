"""What limits the free reader beyond blur (7 Dec 2026, Fable S2/S3): the pure parts."""
from __future__ import annotations

import importlib.util
from pathlib import Path

from app import free_number_reader as fr

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("limits_replay", ROOT / "tools/picture_benchmark_readonly/limits_replay.py")
lr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lr)


def test_one_digit_numerator_neighbours_keep_the_set_total():
    out = lr.numerator_neighbours("130/187")
    assert "136/187" in out and "120/187" in out and "130/187" not in out and len(out) == 27
    assert all(n.endswith("/187") for n in out)
    assert lr.numerator_neighbours("OP10-111") == [] and lr.numerator_neighbours("") == []


VALID = {"136/187": {"テラパゴスex", "Terapagos ex"}, "130/187": {"Someone else"}, "046/80": {"メガジガルデex"},
         "042/80": {"Other"}, "048/80": {"Another"}}


def test_a_valid_read_is_left_to_today():
    out = lr.neighbour_decision(["130/187"], VALID, "Terapagos ex", fr.name_agrees, fr.bare)
    assert out == {"tried": False, "neighbours": 0, "number": None, "why": "NO_NEIGHBOUR"}


def test_exactly_one_neighbour_with_the_printed_name_is_accepted():
    out = lr.neighbour_decision(["131/187"], VALID, "テラパゴスex", fr.name_agrees, fr.bare)
    assert out["why"] == "SEVERAL" and out["number"] is None          # 130 and 136 both exist: refused
    valid = {"136/187": VALID["136/187"]}
    assert lr.neighbour_decision(["135/187"], valid, "テラパゴスex", fr.name_agrees, fr.bare)["number"] == "136/187"
    assert lr.neighbour_decision(["135/187"], valid, "Pikachu", fr.name_agrees, fr.bare)["why"] == "NAME_DISAGREES"
    assert lr.neighbour_decision(["044/080"], {"046/80": VALID["046/80"]}, "メガジガルデex", fr.name_agrees, fr.bare)["number"] == "046/80"


def test_the_summary_counts_rights_wrongs_and_name_limits():
    def row(split, tried, number, right, today, name_ok, reason, sharp, era="current"):
        return {"split": split, "game": "POKEMON_TCG", "photo_era": era, "today_right": today,
                "neighbour": {"tried": tried, "neighbours": 1 if number else 0, "number": number, "why": "ACCEPTED" if number else "NO_NEIGHBOUR"},
                "neighbour_right": right, "name_ok": name_ok, "name_reason": reason, "sharp_name": sharp}
    rows = [row("held_out", True, "136/187", True, False, True, None, 300),
            row("held_out", True, "042/80", False, False, False, "TEXT_READ_NOT_MATCHING", 40),
            row("held_out", False, None, False, True, False, "NO_TEXT_READ", 30),
            row("held_out", False, None, False, True, True, None, 250)]
    out = lr.summary(rows)["held_out"]
    assert out["s2_digit"]["accepted_right"] == 1 and out["s2_digit"]["accepted_wrong"] == 1
    assert out["s2_digit"]["new_rights_over_today"] == 1
    assert out["s3_names"]["name_read_ok"] == 2 and out["s3_names"]["miss_reasons"] == {"TEXT_READ_NOT_MATCHING": 1, "NO_TEXT_READ": 1}
    assert out["s3_names"]["blur_cut_name_band"]["misses_explained"] == 2
    assert lr.name_reason("", "English", None) == "NO_TEXT_READ"
    assert lr.name_reason("Terapagos", "Japanese", "LATIN") == "ASIAN_CARD_LATIN_READ"


def test_read_only_and_reachable():
    source = (ROOT / "tools/picture_benchmark_readonly/limits_replay.py").read_text(encoding="utf-8")
    assert "put_" not in source and "insert " not in source.lower() and "statements_are_reads(" in source
    job = (ROOT / "tools/picture_benchmark_readonly/picture_benchmark_readonly.py").read_text(encoding="utf-8")
    assert '== "LIMITS_REPLAY"' in job and "limits_replay.run()" in job
