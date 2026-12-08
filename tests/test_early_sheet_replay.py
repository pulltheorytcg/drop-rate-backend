"""Section C on replay with the early path (early_sheet_replay.py, 8 Dec 2026): the scoring and the gate."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

TOOLS = Path(__file__).resolve().parents[1] / "tools" / "picture_benchmark_readonly"
sys.path.insert(0, str(TOOLS))
spec = importlib.util.spec_from_file_location("early_sheet_replay_test", TOOLS / "early_sheet_replay.py")
es = importlib.util.module_from_spec(spec)
spec.loader.exec_module(es)


def row(held, shown=True, right=True, by="NAME", tiles=1, printing=True, game="OP"):
    return {"held_out": held, "shown": shown, "right": right, "by": by, "tiles": tiles, "printing_in_tiles": printing,
            "game": game}


def test_scores_split_by_section_c_and_by_branch():
    out = es.summarise([row(True), row(True, by="PICTURE", tiles=3, printing=False), row(False, shown=False),
                        row(False, right=False, tiles=2)])
    assert out["held_out"] == {"scans": 2, "shown": 2, "right": 2, "wrong": 0, "printing_in_tiles": 1,
                               "tiles_p50": 3, "tiles_max": 3, "more_than_one_tile": 1, "one_tap_right_printing": 1,
                               "only_one_tile_and_right": 1, "needs_not_here": 1, "why_not_in_tiles": {}}
    assert out["tuning"]["wrong"] == 1 and out["all"]["shown"] == 3
    assert out["by_branch"]["PICTURE"]["right"] == 1 and out["by_branch"]["NAME"]["wrong"] == 1
    assert out["gate"]["passes"] is True                     # tuning wrongs do not fail the held-out gate


def test_a_held_out_wrong_fails_the_gate():
    assert es.summarise([row(True, right=False)])["gate"]["passes"] is False
    assert es.score([])["tiles_p50"] is None


def test_why_the_printing_was_not_a_tile():
    rows = [{"provider_id": "A", "image_url": "u1", "name": "Kyros"}, {"provider_id": "A_p1", "image_url": "u1", "name": "Kyros"},
            {"provider_id": "B", "image_url": "u2", "name": "Kyros (JP)"}, {"provider_id": "C", "image_url": "u3", "name": "Other"}]
    ok = lambda r: r["name"].startswith("Kyros")  # noqa: E731
    assert es.miss_reason(rows, {"A"}, set(), set(), ok, 12) == "truth_printing_unknown"
    assert es.miss_reason(rows, {"A"}, {"Z"}, set(), ok, 12) == "not_in_library_for_number"
    assert es.miss_reason(rows, {"A"}, {"C"}, set(), ok, 12) == "filtered_by_name"
    assert es.miss_reason(rows, {"A"}, {"A_p1"}, set(), ok, 12) == "shared_art_collapsed"     # same art as A
    assert es.miss_reason(rows, set(str(i) for i in range(12)), {"B"}, set(), ok, 12) == "over_tile_limit"
    assert es.miss_reason(rows, {"A"}, {"B"}, set(), ok, 12) == "other"
