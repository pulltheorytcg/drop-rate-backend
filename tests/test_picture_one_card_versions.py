"""One card's printings (speed check 7 Dec 2026): four numbers were locked but never accepted.

Rayleigh OP08-118, Nappa FP-046, Pikachu 58/102 and Goku FB07-010: every reference picture was a printing
of one card, and the picture rule "distinct + ORB" refuses on purpose between versions of one card. Behind
TCG_OCR_PICTURE_ONE_CARD_VERSIONS (off), such a number is accepted on the one-card floor with no version
chosen; the replay measures it as rule "one_card_versions" before it is switched on.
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


def reply(*wholes):
    return {"scores": [{"index": i, "whole": w, "art": w - 0.1, "orb": 5} for i, w in enumerate(wholes)]}


def test_off_the_versions_of_one_card_are_refused_as_before():
    out = fr.picture_verdict(reply(0.81, 0.79), NAPPA, margin=0.08, floor=0.50)
    assert out["picture_accepts"] is False and out["picture_top2_same_card"] is True


def test_on_one_cards_printings_accept_the_card_on_the_floor_without_a_version():
    out = fr.picture_verdict(reply(0.81, 0.79), NAPPA, margin=0.08, floor=0.50, one_card_versions=True)
    assert out["picture_accepts"] is True and out["picture_rule"] == "one_card_versions"
    assert out["picture_pick"]["provider_id"] is None and out["picture_pick"]["name"] == "Nappa"
    low = fr.picture_verdict(reply(0.42, 0.40), NAPPA, margin=0.08, floor=0.50, one_card_versions=True)
    assert low["picture_accepts"] is False                      # a different card's photo stays silent


def test_different_cards_keep_the_production_rule_when_on():
    refs = [NAPPA[0], {"name": "Vegeta", "provider_id": "x", "card_number": "FP-046"}]
    on = fr.picture_verdict(reply(0.81, 0.79), refs, margin=0.08, floor=0.50, one_card_versions=True)
    off = fr.picture_verdict(reply(0.81, 0.79), refs, margin=0.08, floor=0.50)
    assert on == off and on["picture_accepts"] is False


def test_the_paid_order_picks_the_version():
    rows = [{"rank": 1, "provider_id": "583901:FP-046_p1", "hard_rejected": False,
             "candidate_snapshot": {"name": "Nappa", "card_number": "FP-046"}},
            {"rank": 2, "provider_id": "583901:FP-046", "hard_rejected": False,
             "candidate_snapshot": {"name": "Nappa", "card_number": "FP-046"}}]
    record = {"snapped_number": "FP-046", "accepted_by": "PICTURE",
              "picture_pick": {"provider_id": None, "name": "Nappa", "card_number": "FP-046"}}
    assert free_first.choose(record, rows) is rows[0]


def test_the_replay_measures_the_rule_and_counts_the_card_right_on_its_number():
    row = {"references": 2, "whole_top": 0.8, "all_same_name": True, "top2_same_name": True, "art_margin": 0.01,
           "orb_agrees": False, "art_pick_truth": False, "number_right": True}
    assert "one_card_versions" in ps.RULES
    assert ps.picture_accepts(row, 0.08, 0.5, "one_card_versions") and not ps.picture_accepts(row, 0.08, 0.5, "distinct_orb")
    assert ps.picture_right(row, "one_card_versions") and not ps.picture_right(row)
    assert not ps.picture_accepts({**row, "whole_top": 0.4}, 0.08, 0.5, "one_card_versions")


def test_the_setting_is_off_by_default():
    source = (ROOT / "backend/app/settings.py").read_text(encoding="utf-8")
    assert '_boolean("TCG_OCR_PICTURE_ONE_CARD_VERSIONS", False)' in source
    assert "ocr_picture_one_card_versions: bool = False" in source
