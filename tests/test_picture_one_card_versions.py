"""One card's printings (speed check 7 Dec 2026): four numbers were locked but never accepted.

Rayleigh OP08-118, Nappa FP-046, Pikachu 58/102 and Goku FB07-010: every reference picture was a printing
of one card, and the picture rule "distinct + ORB" refuses on purpose between versions of one card.
Lead's conditions (7 Dec): "right" is the right PRINTING; the number-alone route stays closed. Behind
TCG_OCR_PICTURE_ONE_CARD_VERSIONS (off), the card is accepted when it clears the one-card floor AND its
version is decided as today (art margin + ORB). The replay measures it ("one_card_version") and the
version-left-open alternative ("one_card_open") side by side before anything is switched on.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

from app import free_first
from app import free_number_reader as fr

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("picture_signal", ROOT / "tools/picture_benchmark_readonly/picture_signal.py")
ps = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ps)

NAPPA = [{"name": "Nappa", "provider_id": "583901:FP-046", "card_number": "FP-046"},
         {"name": "Nappa", "provider_id": "583901:FP-046_p1", "card_number": "FP-046"}]


def reply(*rows):
    return {"scores": [{"index": i, "whole": w, "art": a, "orb": o} for i, (w, a, o) in enumerate(rows)]}


CLEAR = reply((0.81, 0.78, 25), (0.70, 0.60, 3))     # art lead 0.18, ORB picks 0, whole over the floor


def verdict(r, refs=NAPPA, on=True):
    return fr.picture_verdict(r, refs, margin=0.08, floor=0.50, one_card_versions=on)


def test_off_the_versions_of_one_card_are_refused_as_before():
    out = verdict(CLEAR, on=False)
    assert out["picture_accepts"] is False and out["picture_top2_same_card"] is True


def test_on_the_card_and_its_version_are_decided_as_today():
    out = verdict(CLEAR)
    assert out["picture_accepts"] is True and out["picture_rule"] == "one_card_version"
    assert out["picture_pick"]["provider_id"] == "583901:FP-046" and out["picture_margin"] == 0.18


def test_on_an_unclear_version_a_disagreeing_orb_or_a_low_picture_stays_silent():
    assert verdict(reply((0.81, 0.78, 25), (0.80, 0.74, 3)))["picture_accepts"] is False     # lead 0.04
    assert verdict(reply((0.81, 0.78, 2), (0.70, 0.60, 30)))["picture_accepts"] is False     # ORB picks 1
    assert verdict(reply((0.45, 0.78, 25), (0.40, 0.60, 3)))["picture_accepts"] is False     # under the floor


def test_different_cards_keep_the_production_rule_when_on():
    refs = [NAPPA[0], {"name": "Vegeta", "provider_id": "x", "card_number": "FP-046"}]
    r = reply((0.81, 0.78, 25), (0.79, 0.75, 3))
    assert verdict(r, refs) == verdict(r, refs, on=False)


def test_the_picked_printing_is_shown_first():
    rows = [{"rank": 1, "provider_id": "583901:FP-046_p1", "hard_rejected": False,
             "candidate_snapshot": {"name": "Nappa", "card_number": "FP-046"}},
            {"rank": 2, "provider_id": "583901:FP-046", "hard_rejected": False,
             "candidate_snapshot": {"name": "Nappa", "card_number": "FP-046"}}]
    record = {"snapped_number": "FP-046", "accepted_by": "PICTURE", "picture_pick": verdict(CLEAR)["picture_pick"]}
    assert free_first.choose(record, rows) is rows[1]


def row(**over):
    return {"references": 2, "whole_top": 0.8, "all_same_name": True, "top2_same_name": True, "art_margin": 0.2,
            "orb_agrees": True, "art_pick_truth": True, "truth_by_name": False, "number_right": True, **over}


def test_the_replay_scores_the_printing_for_the_version_rule():
    assert {"one_card_version", "one_card_open"} <= set(ps.RULES)
    assert ps.picture_accepts(row(), 0.08, 0.5, "one_card_version") and ps.picture_right(row(), "one_card_version")
    assert not ps.picture_right(row(art_pick_truth=False), "one_card_version")        # wrong version = wrong
    assert not ps.picture_right(row(truth_by_name=True), "one_card_version")          # printing unknown
    assert not ps.picture_accepts(row(art_margin=0.02), 0.08, 0.5, "one_card_version")
    assert not ps.picture_accepts(row(orb_agrees=False), 0.08, 0.5, "one_card_version")


def test_the_replay_scores_the_card_for_the_version_left_open():
    unclear = row(art_margin=0.0, orb_agrees=False, art_pick_truth=False)
    assert ps.picture_accepts(unclear, 0.08, 0.5, "one_card_open") and ps.picture_right(unclear, "one_card_open")
    assert not ps.picture_accepts(row(whole_top=0.4), 0.08, 0.5, "one_card_open")
    assert not ps.picture_accepts(unclear, 0.08, 0.5, "distinct_orb")          # today's rule unchanged


def test_the_setting_is_off_by_default():
    source = (ROOT / "backend/app/settings.py").read_text(encoding="utf-8")
    assert '_boolean("TCG_OCR_PICTURE_ONE_CARD_VERSIONS", False)' in source
    assert "ocr_picture_one_card_versions: bool = False" in source


def test_elsewhere_the_one_card_rules_are_distinct_orb():
    """Replay 7 Dec 2026, run 24248231: a One Piece scan misread as a valid 005/80, references of two
    differently named rows (art margin 0.178, ORB disagreeing) was accepted by both one-card rules."""
    wrong = {"references": 2, "whole_top": 0.7, "all_same_name": False, "top2_same_name": False,
             "art_margin": 0.178, "orb_agrees": False}
    for rule in ps.ONE_CARD_RULES:
        assert ps.picture_accepts(wrong, 0.08, 0.5, rule) is ps.picture_accepts(wrong, 0.08, 0.5, "distinct_orb") is False
        assert ps.picture_accepts({**wrong, "orb_agrees": True}, 0.08, 0.5, rule)
        assert not ps.picture_accepts({**wrong, "orb_agrees": True, "top2_same_name": True}, 0.08, 0.5, rule)
