"""Bench recipes R2-R6 (Fable, 8 Dec 2026): picture first, then confirm. Pure parts and the dev-fit / test-once report."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools" / "picture_benchmark_readonly"
sys.path.insert(0, str(TOOLS))


def load(name):
    spec = importlib.util.spec_from_file_location(f"{name}_recipes_test", TOOLS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


r = load("recipes")
sb = load("scan_bench")
rr = load("recall_replay")


def test_number_agreement_tolerates_ocr_confusions_and_partials():
    assert r.number_agreement("BT18-043UC | Auto", "BT18-043")[0] == 1.0
    assert r.number_agreement("8T18-O43UC", "BT18-043")[0] == 1.0             # B/8 and O/0 folded on both sides
    assert r.number_agreement("BT18-048", "BT18-043")[0] == 0.8               # 3/8 look alike
    assert r.number_agreement("BT18-041", "BT18-043")[0] == 0.6
    assert r.number_agreement("2l1/197 ex", "211/197")[0] == 1.0
    assert r.number_agreement("011/197", "211/197")[0] == 0.6
    assert r.number_agreement("something 119 here", "OP06-119")[0] == 0.5     # last three digits
    assert r.number_agreement("OP06 thing", "OP06-119")[0] == 0.25            # set prefix only
    assert r.number_agreement("OP06-118", "OP05-119")[0] == 0.0


def test_name_agreement_tolerates_dropped_letters_and_set_reads():
    assert r.name_agreement("MijorinNorthGalaxyWarror | BATTLE", "Mijorin, North Galaxy Warrior")[0] >= 0.85
    assert r.name_agreement("Son Goku | BATTLE", "Mijorin, North Galaxy Warrior")[0] == 0.0
    assert r.set_agreement("SV3 211/197", "211/197", "sv3")[0] == 1.0
    assert r.set_agreement("2ll/l97", "211/197", None)[0] == 1.0
    assert r.set_agreement("nothing", "211/197", None)[0] == 0.0


def cand(number, name, score, **extra):
    return {"number": number, "name": name, "agreement": {"score": score, "number": 1.0, "name": 0.0, "set": 0.0}, **extra}


def test_r2_accepts_only_above_the_floor_and_ahead_of_another_number():
    shortlist = [cand("OP06-119", "Sanji", 0.9), cand("OP06-119", "Sanji", 0.85), cand("OP06-118", "Zoro", 0.5)]
    assert r.r2_decide(shortlist, 5, 0.8, 0.3)["number"] == "OP06-119"        # versions of one number never count
    assert r.r2_decide(shortlist, 5, 0.95, 0.0) is None                       # under the floor
    close = [cand("OP06-119", "Sanji", 0.9), cand("OP06-118", "Zoro", 0.8)]
    assert r.r2_decide(close, 5, 0.5, 0.2) is None                            # another number too close
    assert r.r2_decide(close, 1, 0.5, 0.2)["number"] == "OP06-119"            # K=1 sees only the first


def test_fit_chooses_the_most_right_with_zero_wrong_and_scores_test_once():
    rows = [{"want": 1, "score": 0.9}, {"want": 1, "score": 0.7}, {"want": 0, "score": 0.6}]

    def decide(row, floor):
        return row if row["score"] >= floor else None

    def right(row, chosen):
        return row["want"] == 1
    fitted = r.fit(rows, decide, [(0.5,), (0.65,), (0.8,)], right)
    assert fitted == {"point": (0.65,), "right": 2, "wrong": 0}
    assert r.score_once(rows, decide, (0.5,), right) == {"scans": 3, "answered": 3, "right": 2, "wrong": 1}
    assert r.score_once(rows, decide, None, right)["answered"] == 0


class FakeIndex:
    def __init__(self, rows):
        import numpy as np
        from app import recognition_quick_index as qi
        built = qi.QuickIndex.empty().merged(qi.compact(rows), max_rows=100, stamp=None)
        self.hashes, self.starts, self.ids, self.rows = built.hashes, built.starts, built.ids, built.rows
        self.np = np


def test_hash_shortlist_returns_the_nearest_library_pictures():
    import uuid
    near, far = uuid.uuid4(), uuid.uuid4()
    photo = int("f" * 64, 16)
    rows = [{"id": near, "system_code": "OP", "card_number": "OP01-001", "version": 1,
             "source_hashes": [(photo ^ 1).to_bytes(32, "big")]},
            {"id": far, "system_code": "OP", "card_number": "OP01-002", "version": 1,
             "source_hashes": [(0).to_bytes(32, "big")]}]
    index = FakeIndex(rows)
    assert sb.hash_topn(index, [photo], 1) == [near.hex]
    assert sb.hash_topn(index, [photo], 5) == [near.hex, far.hex]
    assert sb.hash_topn(index, [], 5) == []
    assert sb.hash_order(index, [photo]) == [near.hex, far.hex]          # (a): the whole library, nearest first


def bench_row(split, free, cands, truth=("OP06-119", "Sanji"), **extra):
    return {"split": split, "game": "ONE_PIECE_CARD_GAME", "card_kind": "standard", "truth_number": truth[0], "truth_name": truth[1],
            "truth_ids": ["p1"], "outcomes": {"free_reader/fr1-today": free, "paid_stored/v1": "CORRECT"},
            "r2": {"cands": cands, "truth_card_rank": 0, "truth_printing_rank": 0, "truth_in_hash": True, "truth_in_text": False,
                   "ms": 900.0, "ms_parts": {"whole_read": 3000.0, "shortlist": 120.0, "photo_vector": 0.0,
                                             "reference_vectors": 4000.0, "rank_agree": 5.0, "orb": 60.0,
                                             "added_with_reuse": 605.0}},
            "r6": {"read_disagrees": False}, **extra}


def test_report_fits_on_dev_and_scores_test_once_with_r1_beside():
    good = [cand("OP06-119", "Sanji", 0.95, provider_id="p1", art=0.9, inliers=40),
            cand("OP06-119", "Sanji", 0.9, provider_id="p2", art=0.6), cand("OP01-001", "Zoro", 0.2)]
    bad = [cand("OP01-001", "Zoro", 0.7, art=0.5, inliers=3), cand("OP06-119", "Sanji", 0.2)]
    rows = [bench_row("dev_fold_0", "SILENT", good), bench_row("dev_fold_1", "SILENT", bad),
            bench_row("test", "CORRECT", good), bench_row("test", "SILENT", bad)]
    out = sb.recipes_report(rows, r, rr.same_number, score_test=True)
    assert out["test_scored"] is True
    assert out["R2"]["dev_fit"]["wrong"] == 0 and out["R2"]["dev_fit"]["right"] == 1
    assert out["R2"]["test_once"]["right"] == 1 and out["R2"]["test_once"]["wrong"] == 0
    assert out["R1_today"]["test"]["right"] == 1 and out["R5_union"]["test_once"]["right"] >= 1
    assert out["R4_printing"]["chosen_margin"] is not None
    assert out["shortlist_recall"]["with_features"] == 4
    assert out["speed_dev"]["parts_ms"]["added_with_reuse"]["p50"] == 605.0 and out["speed_dev"]["parts_ms"]["whole_read"]["scans"] == 2
    assert out["one_piece_confirming_check_dev"] == {"number": 1}


def test_test_is_locked_unless_explicitly_scored():
    good = [cand("OP06-119", "Sanji", 0.95, provider_id="p1", art=0.9, inliers=40), cand("OP01-001", "Zoro", 0.2)]
    rows = [bench_row("dev_fold_0", "SILENT", good), bench_row("dev_fold_1", "SILENT", good),
            bench_row("test", "CORRECT", good)]
    out = sb.recipes_report(rows, r, rr.same_number)
    assert out["test_scored"] is False and out["test_scans"] == 0
    for recipe in ("R2", "R3"):
        assert out[recipe]["test_once"] == "locked"
    assert out["R1_today"]["test"] == "locked" and out["R5_union"]["test_once"] == "locked"
    assert out["R6_paid_check"]["test"] == "locked" and out["R4_printing"]["test_once"] == "locked"


def test_dev_results_are_cross_validated_ranges():
    good = [cand("OP06-119", "Sanji", 0.95, provider_id="p1", art=0.9, inliers=40), cand("OP01-001", "Zoro", 0.2)]
    bad = [cand("OP01-001", "Zoro", 0.7, art=0.5, inliers=3), cand("OP06-119", "Sanji", 0.2)]
    rows = [bench_row(f"dev_fold_{i % 3}", "SILENT", good if i % 2 else bad) for i in range(9)]
    cv = sb.recipes_report(rows, r, rr.same_number)["R2_dev_cross_validated"]
    assert [f["fold"] for f in cv["folds"]] == ["dev_fold_0", "dev_fold_1", "dev_fold_2"]
    assert cv["total_held_out"]["scans"] == 9
    assert cv["range_per_fold"]["right"][0] <= cv["range_per_fold"]["right"][1]
    assert "same_point_in_every_fold" in cv
