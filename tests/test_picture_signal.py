"""Recall step 2, measured (Plan 25, 6 Dec 2026): the picture as second signal among same-number cards."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
FOLDER = ROOT / "tools" / "picture_benchmark_readonly"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, FOLDER / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name, module)
    spec.loader.exec_module(module)
    return module


ps = _load("picture_signal")
job = _load("picture_benchmark_readonly")


def test_reference_query_only_reads_and_looks_up_every_stored_form():
    from app.free_number_reader import fraction_variants
    assert job.statements_are_reads([ps.REFS_SQL])
    assert set(ps.number_forms("019/064", fraction_variants)) >= {"019/064", "19/64", "019/64"}
    assert ps.number_forms("op10-111", fraction_variants) == ["OP10-111"]


def test_truth_is_the_mapped_printing_or_the_same_name():
    truth = {"truth_provider_ids": ["lib-9"], "truth_name": "Kaido (Event Pack Vol. 9)"}
    assert ps.ref_is_truth({"provider_id": "lib-9", "name": "x"}, truth)
    assert not ps.ref_is_truth({"provider_id": "other", "name": "Kaido"}, truth)        # mapped: id only
    shown = {"truth_provider_ids": [], "truth_image_urls": ["https://x/k.png"], "truth_name": "Kaido"}
    assert ps.ref_is_truth({"provider_id": "z", "image_url": "https://x/k.png", "name": "?"}, shown)
    assert not ps.ref_is_truth({"provider_id": "z", "image_url": "https://x/other.png", "name": "Kaido"}, shown)
    unmapped = {"truth_provider_ids": [], "truth_name": "Kaido (Event Pack Vol. 9)"}
    assert ps.ref_is_truth({"provider_id": "other", "name": "Kaido"}, unmapped)
    assert not ps.ref_is_truth({"provider_id": "other", "name": "Piccolo, The Strategist"}, unmapped)
    assert not ps.ref_is_truth({"provider_id": "", "name": "Ka"}, {"truth_name": "Kaido"})   # too short to trust


def test_best_and_the_accept_rule():
    assert ps.best({}) == (None, None, None)
    index, top, margin = ps.best({0: 0.61, 1: 0.70, 2: 0.66})
    assert index == 1 and top == 0.70 and abs(margin - 0.04) < 1e-9
    one = {"references": 1, "whole_top": 0.65}
    assert ps.picture_accepts(one, 0.05, 0.60) and not ps.picture_accepts(one, 0.05, 0.70)
    several = {"references": 3, "art_margin": 0.04}
    assert ps.picture_accepts(several, 0.03, 0.9) and not ps.picture_accepts(several, 0.05, 0.0)
    assert not ps.picture_accepts({"references": 0}, 0.0, 0.0)


def row(name_ok=False, number_right=True, refs=None, **picture):
    return {"name_ok": name_ok, "number_right": number_right, "references": refs, **picture}


def test_grid_counts_name_or_picture_and_a_wrong_pick_is_wrong():
    rows = [row(name_ok=True),                                                     # today's rule
            row(refs=2, art_margin=0.06, art_pick_truth=True),                     # picture right
            row(refs=2, art_margin=0.06, art_pick_truth=False),                    # picture picks the wrong version
            row(refs=1, whole_top=0.72, whole_pick_truth=True),
            row(number_right=False, refs=1, whole_top=0.9, whole_pick_truth=True),  # wrong number: wrong
            row()]                                                                  # no valid number
    out = ps.grid(rows)
    assert out["name_only"] == {"accepted": 1, "right": 1}
    assert out["margin_0.05_floor_0.7"] == {"accepted": 5, "right": 3, "wrong": 2, "wrong_rate": 0.4}
    assert out["margin_0.08_floor_0.7"]["accepted"] == 3                           # art margins 0.06 < 0.08
    assert ps.choose(out, 0.02) is None
    clean = ps.grid(rows[:2] + rows[3:4])
    assert ps.choose(clean, 0.02) == "margin_0.05_floor_0.7"                       # most answers, none wrong


class FakeEmbedder:
    """A picture's 'embedding' is its mean colour, so similar colours are similar cards."""
    def embed(self, image):
        vector = np.asarray(image.convert("RGB").resize((4, 4)), np.float32).mean(axis=(0, 1)) + 1.0
        return vector / np.linalg.norm(vector)


def test_measure_scores_each_same_number_picture_and_marks_the_truth():
    import io
    def png(colour):
        buffer = io.BytesIO(); Image.new("RGB", (63, 88), colour).save(buffer, "PNG"); return buffer.getvalue()
    refs = [{"image_url": "https://x/red.png", "name": "Luffy", "provider_id": "a"},
            {"image_url": "https://x/blue.png", "name": "Luffy (Parallel)", "provider_id": "b"},
            {"image_url": "https://x/missing.png", "name": "Luffy", "provider_id": "c"}]
    pictures = {"https://x/red.png": png((200, 20, 20)), "https://x/blue.png": png((20, 20, 200))}
    out = ps.measure(Image.new("RGB", (63, 88), (190, 30, 25)), refs, pictures, FakeEmbedder(), lambda im: im,
                     {"truth_provider_ids": ["a"], "truth_name": "Monkey.D.Luffy"})
    assert out["references"] == 2 and out["art_pick_truth"] is True and out["whole_pick_truth"] is True
    assert out["art_margin"] > 0 and out["truth_among_references"] and not out["truth_by_name"]
    # The parallel shares the name; with a mapped printing it is not the truth, so a wrong-version pick counts wrong.
    blue = ps.measure(Image.new("RGB", (63, 88), (25, 30, 190)), refs, pictures, FakeEmbedder(), lambda im: im,
                      {"truth_provider_ids": ["a"], "truth_name": "Monkey.D.Luffy"})
    assert blue["art_pick_truth"] is False


def test_name_route_looks_up_clean_name_lines_only():
    assert ps.candidate_names("Rage Shenron | SR | Rage   Shenron | x" + " | " + "y" * 50) == ["rage shenron"]
    assert ps.candidate_names("") == []
    assert job.statements_are_reads([ps.NAME_REFS_SQL])


def test_combined_grid_counts_all_three_routes_out_of_all_scans():
    rows = [row(name_ok=True),                                                          # name (today)
            row(refs=2, art_margin=0.06, art_pick_truth=True),                          # step 2
            row(number_right=False, name_references=3, name_art_margin=0.09, name_art_pick_truth=True),   # step 5 right
            row(number_right=False, name_references=1, name_whole_top=0.8, name_whole_pick_truth=False),  # step 5 wrong
            row(number_right=False)]                                                    # silent
    out = ps.combined_grid(rows)["margin_0.05_floor_0.7"]
    assert out == {"accepted": 4, "right": 3, "wrong": 1, "by_name_route": 2, "wrong_rate": 0.25,
                   "right_first_of_all": 0.6}
    assert ps.combined_grid(rows[:3])["margin_0.08_floor_0.7"]["right_first_of_all"] == 0.667   # 0.06 < 0.08


def test_rules_abstain_between_versions_and_need_orb_when_asked():
    versions = row(refs=2, art_margin=0.09, art_pick_truth=False, top2_same_name=True, orb_agrees=True)
    cards = row(refs=3, art_margin=0.09, art_pick_truth=True, top2_same_name=False, orb_agrees=False)
    single = row(refs=1, whole_top=0.8, whole_pick_truth=True)
    assert ps.picture_accepts(versions, 0.05, 0.7, "any") and not ps.picture_accepts(versions, 0.05, 0.7, "distinct")
    assert ps.picture_accepts(cards, 0.05, 0.7, "distinct") and not ps.picture_accepts(cards, 0.05, 0.7, "distinct_orb")
    assert not ps.picture_accepts(cards, 0.05, 0.7, "unique") and ps.picture_accepts(single, 0.05, 0.7, "unique")
    assert ps.threshold("margin_0.03_floor_0.5") == (0.03, 0.5)


def test_rule_report_lists_held_out_wrong_picks_by_kind():
    tuning = [row(refs=1, whole_top=0.8, whole_pick_truth=True)] * 3
    held = [row(refs=2, art_margin=0.09, art_pick_truth=False, top2_same_name=True, orb_agrees=True,
                pick_name="Kaido (Parallel)", truth_name="Kaido", pick_number="OP08-118", truth_number="OP08-118"),
            row(refs=2, art_margin=0.09, art_pick_truth=False, top2_same_name=False, orb_agrees=True,
                pick_name="Shanks", truth_name="Kaido", pick_number="OP08-118", truth_number="OP08-118"),
            row(number_right=False, refs=1, whole_top=0.9, whole_pick_truth=True, pick_name="Kaido", truth_name="Kaido")]
    out = ps.rule_report(tuning, held, 0.02)
    kinds = [w["kind"] for w in out["any"]["held_out_wrong_picks"]]
    assert kinds == ["VERSION", "DIFFERENT_CARD", "WRONG_NUMBER"]
    assert [w["kind"] for w in out["distinct"]["held_out_wrong_picks"]] == ["DIFFERENT_CARD", "WRONG_NUMBER"]
    assert set(out) == set(ps.RULES) and out["unique"]["chosen_on_tuning"]
