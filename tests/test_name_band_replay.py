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
         "today": "SILENT", "band_960": "RIGHT", "band_2000": "RIGHT", "ms_band_960": 300.0, "ms_band_2000": 500.0,
         "info_ONE_PIECE_CARD_GAME": "SILENT", "info_POKEMON_TCG": "SILENT"}
    r.update(over)
    return r


def test_summary_scores_arms_splits_and_late_read_time():
    rows = [row(), row(band_2000="WRONG"), row(today="RIGHT", band_960="RIGHT", band_2000="RIGHT", ms_band_960=None,
                                                ms_band_2000=None, game="ONE_PIECE_CARD_GAME", info_ONE_PIECE_CARD_GAME="RIGHT")]
    out = nbr.summary(rows)
    held = out["held_out"]
    assert held["today"]["right"] == 1 and held["band_960"] == {"right": 3, "wrong": 0, "wrong_share_of_scans": 0.0}
    assert held["band_2000"]["wrong"] == 1 and held["gained_over_today"]["band_960"] == 2
    assert held["by_game"]["DRAGON_BALL_SUPER_MASTERS"]["band_960"] == 2
    assert out["ms_band_960"] == {"ran_on": 2, "p50": 300.0, "p95": 300.0, "main_plus_band_p95": 1200.0}
    assert out["all"]["scans"] == 3


def test_verdicts():
    same = lambda a, b: a == b  # noqa: E731
    assert nbr.verdict({"would_accept": False}, "X", same) == "SILENT"
    assert nbr.verdict({"would_accept": True, "snapped_number": "X"}, "X", same) == "RIGHT"
    assert nbr.verdict({"would_accept": True, "snapped_number": "Y"}, "X", same) == "WRONG"
