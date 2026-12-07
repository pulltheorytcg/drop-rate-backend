"""eBay asking for Masters: "Dragon Ball Super" / "DBS" with the exact BT number is game evidence,
a rarity typed after the number (CR) is not a different number, and graded triggers are logged
(7 Dec 2026). Outlier, dispersion, condition and graded rules are unchanged."""
from __future__ import annotations

import pytest

from app.reference_asking_backfill import add_review_examples, record_graded_triggers
from app.reference_asking_estimator import _matches, _reference_spec, graded_trigger
from test_reference_asking_estimator import NOW, estimate, reference, row
from test_reference_asking_masters_set_aliases import RELEASES, masters

WILD = RELEASES[0]  # ("428021", "Z04 Booster -WILD RESURGENCE-", "Wild Resurgence", "BT21-079")


def listing(title, *, number_specific=None, set_specific="Wild Resurgence", **changes):
    aspects = [{"name": "Set", "value": set_specific}] if set_specific else []
    if number_specific:
        aspects.append({"name": "Card Number", "value": number_specific})
    return [row(i, title=title, localizedAspects=aspects, **changes) for i in range(3)]


def spec_of(ref):
    spec, problem = _reference_spec(ref)
    assert problem is None, problem
    return spec


def reason(rows, ref):
    return _matches(rows[0], ref, spec_of(ref))


@pytest.mark.parametrize("title", [
    "Dragon Ball Super Card - Testcard BT21-079 English Normal NM",
    "BT21-079 Testcard Dragon Ball Super English Normal NM",
    "DBS Testcard BT21-079 Normal NM",
])
def test_dragon_ball_super_or_dbs_with_the_exact_bt_number_is_masters(title):
    assert estimate(listing(title), masters(WILD))["status"] == "READY"


# Real titles from this week's runs (reference_asking_runs rejection examples), each rejected as
# GAME_MISMATCH before. Their own references; whatever the next check says, the game now passes.
REAL_GAME = [
    ("Dragon Ball Super Card - Ultimate Force SSB Vegito BT2-123 SCR Secret Rare",
     dict(name="Ultimate Force SSB Vegito", card_number="BT2-123", set_id="428002",
          set_name="Series 2 Booster -UNION FORCE-", rarity="Secret Rare")),
    ("BT32-143 SS Gogeta, Ceaseless Evolution CR Dragon Ball Super Chromatic Ascension",
     dict(name="SS Gogeta, Ceaseless Evolution", card_number="BT32-143", set_id="428032",
          set_name="UB05 Booster -CHROMATIC ASCENSION-", rarity="Chromatic Rare")),
    ("BT31-151 SS Vegito & SS3 Gotenks, Fusion Warrior at Battle's End SCR EN",
     None),  # names no game at all: still not evidence
]


@pytest.mark.parametrize("title,ref", REAL_GAME[:2])
def test_real_titles_no_longer_fail_the_game_check(title, ref):
    value = masters(WILD, **ref, provider_id=ref["set_id"] + ":" + ref["card_number"] + ".png")
    assert reason([row(1, title=title)], value) != "GAME_MISMATCH"


def test_a_title_naming_no_game_still_fails_the_game_check():
    value = masters(WILD, name="SS Vegito & SS3 Gotenks, Fusion Warrior at Battle's End", card_number="BT31-151",
                    set_id="428031", set_name="UB04 Booster -IMPACT BEYOND DIMENSIONS-",
                    provider_id="428031:BT31-151.png")
    assert reason([row(1, title=REAL_GAME[2][0])], value) == "GAME_MISMATCH"


def test_real_cr_suffix_in_the_number_specific_is_the_same_number():
    title = "Bandai Dragon Ball Masters Super BT32-151 CR SSB Vegeta Ceaseless Evolution Foil"
    value = masters(WILD, name="SSB Vegeta, Ceaseless Evolution", card_number="BT32-151", set_id="428032",
                    set_name="UB05 Booster -CHROMATIC ASCENSION-", provider_id="428032:BT32-151.png")
    rows = [row(1, title=title, localizedAspects=[{"name": "Card Number", "value": "BT32 151 CR"}])]
    assert reason(rows, value) != "CARD_NUMBER_MISMATCH"
    assert estimate(listing("DBS Masters Testcard BT21-079 English Normal NM", number_specific="BT21 079 CR"),
                    masters(WILD))["status"] == "READY"


# Negatives that must still reject.
def test_fusion_world_named_anywhere_still_rejects():
    rows = listing("Dragon Ball Super Fusion World Testcard BT21-079 English Normal NM")
    assert reason(rows, masters(WILD)) == "GAME_MISMATCH"


@pytest.mark.parametrize("number", ["FB01-079", "FS01-079", "FP-079"])
def test_a_fusion_world_number_against_a_masters_reference_still_rejects(number):
    rows = listing(f"Dragon Ball Super Testcard {number} English Normal NM")
    assert reason(rows, masters(WILD)) in {"GAME_MISMATCH", "CARD_NUMBER_MISMATCH"}
    assert estimate(rows, masters(WILD))["status"] != "READY"


def test_the_number_in_a_different_set_still_rejects():
    rows = listing("Dragon Ball Super Testcard BT21-079 English Normal NM", set_specific="Critical Blow")
    assert reason(rows, masters(WILD)) == "SET_MISMATCH"


@pytest.mark.parametrize("grade", ["PSA 10", "BGS 9.5"])
def test_a_named_grader_and_grade_still_rejects_and_is_logged(grade):
    rows = listing(f"DBS Testcard BT21-079 Normal {grade}")
    assert reason(rows, masters(WILD)) == "GRADED_OR_SLAB"
    assert graded_trigger(rows[0]).startswith("text:" + grade.lower().split(".")[0])


def test_the_prb_reprint_is_not_the_original_printing():
    law = reference(provider="Punk Records", system_code="ONE_PIECE_CARD_GAME", language="English",
                    provider_id="OP05-069_r1", set_id="569201",
                    set_name="Premium Booster -ONE PIECE CARD THE BEST- [PRB-01]", name="Trafalgar Law",
                    card_number="OP05-069", finish="Foil", rarity="SR")
    rows = [row(1, title="Trafalgar Law OP05-069 SR One Piece TCG Holo Super Rare", localizedAspects=[])]
    assert reason(rows, law) == "SET_MISMATCH"


def test_graded_triggers_are_counted_and_kept_without_changing_any_decision():
    report = {"rejections": {}}
    rows = [row(1, title="Pokemon Charizard 4/102 Base Set PSA 10"),
            row(2, title="Pokemon Charizard 4/102 Base Set Holo", conditionId="2750"),
            row(3, title="Pokemon Charizard 4/102 Base Set Holo", localizedAspects=[{"name": "Grade", "value": "9"}]),
            row(4)]
    record_graded_triggers(report, rows)
    assert report["graded_triggers"] == {"text:psa 10": 1, "condition_id:2750": 1, "specific:grade": 1}
    assert [e["trigger"] for e in report["graded_trigger_examples"]] == [
        "text:psa 10", "condition_id:2750", "specific:grade=9"]
    for candidate in rows[:3]:
        assert _matches(candidate, reference(), spec_of(reference())) == "GRADED_OR_SLAB"
    assert graded_trigger(rows[3]) is None


def test_a_graded_rejection_example_names_its_trigger():
    report = {"rejections": {}}
    rows = [dict(row(1, title="Pokemon Charizard 4/102 Base Set Holo PSA 9"), _evidence_acquisition="GET_ITEM")]
    result = estimate(rows)
    add_review_examples(report, reference(), rows, result, NOW)
    example = report["rejection_examples"][0]
    assert example["reason"] == "GRADED_OR_SLAB"
    assert example["listing_evidence"]["graded_trigger"] == "text:psa 9"
