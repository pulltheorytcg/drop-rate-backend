"""Why the small name-band cut misses (8 Dec 2026, measurement only): the pure parts."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools/picture_benchmark_readonly"))
spec = importlib.util.spec_from_file_location("band_diag", ROOT / "tools/picture_benchmark_readonly/band_diag.py")
bd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bd)

CARD = (100.0, 200.0, 630.0, 880.0)


def test_crops_and_fit():
    out = bd.crops((0.03, 0.18), (0.1, 0.15, 0.6, 0.2))
    assert out["built"] == (0.0, 0.03, 1.0, 0.18)
    assert [round(v, 3) for v in out["padded_wide"]] == [-0.06, -0.01, 1.06, 0.22]
    assert set(out) == {"built", "padded", "wide", "padded_wide", "name_box"}
    assert bd.fits((0.1, 0.15, 0.6, 0.2), out["built"]) is False        # bottom of the line below the band
    assert bd.fits((0.1, 0.05, 0.6, 0.1), out["built"]) is True and bd.fits(None, out["built"]) is None
    assert "name_box" not in bd.crops((0.03, 0.18), None)


def test_box_shares_and_pixels():
    pts = [[163, 244], [478, 244], [478, 288], [163, 288]]
    assert bd.box_shares(pts, CARD) == (0.1, 0.05, 0.6, 0.1)
    assert bd.to_pixels((-0.5, 0.0, 1.0, 2.0), CARD, (800, 1200)) == (0, 200, 730, 1200)


def test_summary_counts_skips_and_crops():
    rows = [{"split": "held_out", "today": "SILENT", "late_skip": "NO_NUMBER_SNAPPED", "built": "SILENT",
             "name_box": (0.1, 0.05, 0.6, 0.1), "fits_built": True, "crops": {"built@960": "SILENT", "padded@960": "RIGHT"}},
            {"split": "held_out", "today": "RIGHT", "late_skip": "ACCEPTED_ALREADY", "built": "RIGHT", "name_box": None,
             "fits_built": None, "crops": {"built@960": "RIGHT", "padded@960": "RIGHT"}}]
    held = bd.summary(rows)["held_out"]
    assert held["why_no_late_read"] == {"NO_NUMBER_SNAPPED": 1} and held["whole_card_name_found"] == 1
    assert held["right_by_crop"] == {"built@960": 1, "padded@960": 2} and held["wrong_by_crop"]["padded@960"] == 0
