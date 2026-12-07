"""Capture measures, hits against misses (7 Dec 2026, Fable step A): the separation arithmetic."""
from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FOLDER = ROOT / "tools" / "picture_benchmark_readonly"
spec = importlib.util.spec_from_file_location("capture_measures", FOLDER / "capture_measures.py")
cm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cm)


def rows():
    out = [{"game": "ONE_PIECE_CARD_GAME", "miss": True, "sharpness_card": s, "tilt_deg": t, "card_found": False}
           for s, t in ((20, 7), (35, 9), (50, 1), (40, 12))]
    out += [{"game": "ONE_PIECE_CARD_GAME", "miss": False, "sharpness_card": s, "tilt_deg": t, "card_found": True}
            for s, t in ((300, 0.5), (220, 1.0), (45, 0.8), (500, 2.0))]
    return out


def test_the_best_cut_per_measure_and_side():
    blur = cm.best_threshold(rows(), "sharpness_card", "low")
    # cut 40 (3 of 4 misses, no hit) ties cut 50 (4 of 4, one hit) on Youden; the stricter, first one is kept
    assert blur["worse_when"] == "<=" and blur["cut"] == 40 and blur["misses_explained"] == 3 and blur["hits_also_flagged"] == 0
    tilt = cm.best_threshold(rows(), "tilt_deg", "high")
    assert tilt["worse_when"] == ">=" and tilt["cut"] == 7 and tilt["misses_explained"] == 3 and tilt["hits_also_flagged"] == 0
    assert cm.best_threshold([r for r in rows() if r["miss"]], "tilt_deg", "high") is None     # no hits: nothing to separate
    assert cm.best_threshold(rows(), "perspective", "high") is None                          # not measured


def test_both_sides_for_card_size():
    data = [{"miss": True, "card_width_share": 0.6}, {"miss": True, "card_width_share": 0.99},
            {"miss": False, "card_width_share": 0.85}, {"miss": False, "card_width_share": 0.88}]
    best = cm.best_threshold(data, "card_width_share", "both")
    assert best["misses_explained"] == 1 and best["hits_also_flagged"] == 0


def test_the_summary_combines_the_best_rules_per_game():
    out = cm.summary(rows())
    together = out["all"]["best_together"]
    assert together["misses_explained"] == 3 and together["of_misses"] == 4 and together["hits_also_flagged"] == 0
    assert out["all"]["card_outline_found"] == {"misses": 0, "hits": 4}
    assert out["by_game"]["ONE_PIECE_CARD_GAME"]["scans"] == 8
    assert out["all"]["by_measure"][0]["j"] >= out["all"]["by_measure"][-1]["j"]


def test_read_only_and_reachable():
    source = (FOLDER / "capture_measures.py").read_text(encoding="utf-8")
    assert "put_" not in source and "insert " not in source.lower() and "statements_are_reads(" in source
    job = (FOLDER / "picture_benchmark_readonly.py").read_text(encoding="utf-8")
    assert '== "CAPTURE_MEASURES"' in job and "capture_measures.run()" in job
