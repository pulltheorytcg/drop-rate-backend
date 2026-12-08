"""The built late name read's replay (8 Dec 2026, measurement only): the pure parts."""
from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("name_band_replay", ROOT / "tools/picture_benchmark_readonly/name_band_replay.py")
nbr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(nbr)


def row(**over):
    r = {"split": "held_out", "photo_era": "current", "game": "DRAGON_BALL_SUPER_MASTERS", "ms_main": 900.0,
         "today": "SILENT", "band_960": "RIGHT", "band_2000": "RIGHT", "whole": "RIGHT", "ms_band_960": 300.0,
         "ms_band_2000": 500.0, "ms_whole": 1500.0, "skip_band_960": None,
         "info_ONE_PIECE_CARD_GAME": "SILENT", "info_POKEMON_TCG": "SILENT"}
    r.update(over)
    return r


def test_summary_scores_arms_splits_and_late_read_time():
    rows = [row(), row(band_2000="WRONG"), row(today="RIGHT", band_960="RIGHT", band_2000="RIGHT", ms_band_960=None,
                                                ms_band_2000=None, ms_whole=None, skip_band_960="ACCEPTED_ALREADY",
                                                game="ONE_PIECE_CARD_GAME", info_ONE_PIECE_CARD_GAME="RIGHT")]
    out = nbr.summary(rows)
    held = out["held_out"]
    assert held["today"]["right"] == 1 and held["band_960"] == {"right": 3, "wrong": 0, "wrong_share_of_scans": 0.0}
    assert held["band_2000"]["wrong"] == 1 and held["gained_over_today"]["band_960"] == 2
    assert held["by_game"]["DRAGON_BALL_SUPER_MASTERS"]["band_960"] == 2
    late = out["ms_band_960"]
    assert late["ran_on"] == 2 and late["late_p50"] == 300.0 and late["only_scans_with_late_read_p95"] == 1200.0
    assert late["whole_read_p95"] == 1200.0 and late["whole_read_p50"] == 1200.0      # 900+300, 900+300, 900
    assert out["ms_whole"]["whole_read_p95"] == 2400.0
    assert out["ms_whole"]["reader_cpu_share"]["one_scan_every_5s"] == round((2.4 + 2.4 + 0.9) / 3 / 5 / 4, 3)
    assert out["late_skip"]["band_960"] == {"ACCEPTED_ALREADY": 1}
    assert out["all"]["scans"] == 3


def test_verdicts():
    same = lambda a, b: a == b  # noqa: E731
    assert nbr.verdict({"would_accept": False}, "X", same) == "SILENT"
    assert nbr.verdict({"would_accept": True, "snapped_number": "X"}, "X", same) == "RIGHT"
    assert nbr.verdict({"would_accept": True, "snapped_number": "Y"}, "X", same) == "WRONG"
