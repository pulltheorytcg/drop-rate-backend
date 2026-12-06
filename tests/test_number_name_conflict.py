"""A misread digit against a clearly read name (scan test 4 Dec 2026).

Vegeta FB05-039 was read as "FB05-030" (number 0.79, name 0.99); FB05-030 is
Son Goku. The right printing, one digit away in the same set, was never
picture-compared and a parallel from another set was offered first. These
checks pin the fix: the read name's same-set printings one character from the
read number are compared first and offered first, and never taken by itself.
"""
from __future__ import annotations

import asyncio

import pytest

from app import recognition_engine as engine
from app import recognition_auto_accept as auto
from app.reference_library import full_number_set_prefix
from app.recognition_vision import RecognitionObservation


def observation(**overrides) -> RecognitionObservation:
    values = {
        "object_type": "CARD", "game": "Dragon Ball Super Fusion World", "game_confidence": 0.98,
        "language": "English", "language_confidence": 0.99, "name_guess": "Vegeta", "name_confidence": 0.99,
        "set_name_guess": "", "set_name_confidence": 0, "card_number": "FB05-030", "card_number_confidence": 0.79,
        "cost": 2, "cost_confidence": 0.99, "power": None, "power_confidence": 0, "colors": ["Blue"],
        "colors_confidence": 0.94, "attributes": [], "attributes_confidence": 0, "traits": [], "traits_confidence": 0,
        "effect_text": "", "effect_confidence": 0, "rarity_text": "UC", "rarity_confidence": 0.78,
        "card_type_text": "BATTLE", "card_type_confidence": 0.95, "art_treatment_text": "",
        "art_treatment_confidence": 0, "finish_text": "", "finish_confidence": 0, "visible_markers": [],
        "ocr_lines": [], "image_quality": "FAIR", "counterfeit_concerns": [], "notes": [],
    }
    return RecognitionObservation.model_validate({**values, **overrides})


def row(number: str, name: str, variant: str = "") -> dict:
    return {"provider": "Bandai Official", "provider_id": f"583005:{number}{variant}", "base_card_id": number,
            "name": name, "image_url": f"https://example.test/{number}{variant}.webp", "identity_score": 0.4}


TONIGHT = [row("FB05-030", "Son Goku"), row("FB05-030", "Son Goku", "_p1"), row("FB01-058", "Vegeta"),
           row("FB12-020", "Vegeta", "_p1"), row("FB05-038", "Vegeta"), row("FB05-039", "Vegeta"),
           row("FB05-039", "Vegeta", "_p1"), row("FB05-113", "Vegeta")]


def test_tonights_reading_finds_the_same_set_printing_one_digit_away():
    near = engine.number_name_conflict(observation(), TONIGHT)
    # FB05-038 is also a Vegeta one digit away: both are compared and the picture decides.
    assert [item["provider_id"] for item in near] == ["583005:FB05-038", "583005:FB05-039", "583005:FB05-039_p1"]


@pytest.mark.parametrize("changes", [
    {"name_confidence": 0.8},                       # the name is not read clearly
    {"name_guess": "Son Goku"},                     # the number's card has the read name
    {"card_number": "FB05-200"},                    # no card has the read number
    {"card_number": ""},
])
def test_no_conflict_means_nothing_changes(changes):
    assert engine.number_name_conflict(observation(**changes), TONIGHT) == []


def test_one_character_means_one_substitution_insertion_or_deletion():
    assert engine._one_character_apart("FB05-030", "FB05-039")
    assert engine._one_character_apart("020/108", "020/10")
    assert not engine._one_character_apart("FB05-030", "FB05-030")
    assert not engine._one_character_apart("FB05-030", "FB05-093")


def test_the_near_printings_are_picture_compared_first_even_when_their_text_score_is_low(monkeypatch):
    fetched: list[str] = []

    async def hashes(url):
        fetched.append(url)
        return (1, 2, 3)

    monkeypatch.setattr(engine, "reference_image_hashes", hashes)
    monkeypatch.setattr(engine, "hash_similarity", lambda source, reference: 0.7)
    items = [dict(item, identity_score=0.9 if item["name"] == "Son Goku" else 0.1) for item in TONIGHT]
    near = engine.number_name_conflict(observation(), items)
    asyncio.run(engine.attach_provider_visual_evidence((1, 2, 3), items, max_candidates=2, first=near))
    assert fetched[:2] == [near[0]["image_url"], near[1]["image_url"]]
    assert all(item["visual_similarity"] == 0.7 for item in near)


def test_the_near_printings_are_offered_first_and_never_taken_without_a_tap():
    candidates = [{"candidate_snapshot": item, "hard_rejected": False, "id": index}
                  for index, item in enumerate(TONIGHT)]
    candidates[0]["hard_rejected"] = True
    ordered, conflict = engine.number_name_conflict_order(observation(), candidates)
    assert conflict is True
    assert [c["candidate_snapshot"]["provider_id"] for c in ordered[:3]] ==         ["583005:FB05-038", "583005:FB05-039", "583005:FB05-039_p1"]
    assert ordered[-1]["hard_rejected"] is True
    same, none = engine.number_name_conflict_order(observation(name_confidence=0.5), candidates)
    assert none is False and same is candidates
    source = (engine.__file__.replace("recognition_engine.py", "recognition_auto_accept.py"))
    assert '"NUMBER_NAME_CONFLICT" in flags' in open(source, encoding="utf-8").read()
    assert auto  # the blocker lives in assess(); the flag is added by the run itself


def test_the_library_keeps_the_read_sets_printings_of_the_name_for_a_full_number():
    assert full_number_set_prefix("FB05-030") == "FB05-"
    assert full_number_set_prefix("OP10-046") == "OP10-"
    assert full_number_set_prefix("FB05-0") == ""        # partial reads have their own ordering
    assert full_number_set_prefix("020/108") == ""


# --- A clearly read name whose catalogue card was rejected for the number alone -------
# Scan test 4 Dec, Dragon Ball Masters: Cell BT18-051 read as BT18-061 (name 0.99),
# Bulma BT18-097 as BT18-087, Tien Shinhan BT13-045 as BT11-046: in each the right
# card was the first candidate and was hard-rejected for "collector number mismatch".

import plan23_resolver_scenarios as scenario  # noqa: E402


def masters(**overrides):
    return scenario.observation(**{"game": "Dragon Ball Super Masters", "language": "English",
                                   "name_guess": "Cell, Hellish Hellraiser", "name_confidence": 0.99,
                                   "card_number": "BT18-061", "card_number_confidence": 0.88, **overrides})


def cell(index=0, **overrides):
    return scenario.candidate(index, **{"game": "Dragon Ball Super Masters", "system_code": "DRAGON_BALL_SUPER_MASTERS",
                                        "name": "Cell, Hellish Hellraiser", "card_number": "BT18-051",
                                        "language": "English", "set_name": "Dawn of the Z-Legends", **overrides})


def test_the_misread_cards_catalogue_row_is_offered_for_review_not_rejected():
    result = scenario.run(masters(), [cell()], {})
    assert result["decision"] == "NEEDS_REVIEW"
    top = result["top"]
    assert top["candidate_snapshot"]["card_number"] == "BT18-051" and top.get("number_name_conflict") is True
    assert top["signals"]["card_number"]["ocr_conflict"] is True


@pytest.mark.parametrize("changes,cards", [
    ({"name_confidence": 0.9}, None),                                  # name not read clearly enough
    ({"card_number_confidence": 0.99}, None),                          # a number read this clearly is trusted
    ({"card_number": "BT19-161"}, None),                               # three characters: another card
    ({}, [dict(name="Other Card")]),                                   # the name does not match
])
def test_other_cases_stay_rejected(changes, cards):
    candidates = [cell(**(cards[0] if cards else {}))]
    assert scenario.run(masters(**changes), candidates, {})["decision"] == "NO_MATCH"


def test_a_card_matching_both_name_and_number_keeps_the_slip_rejected():
    result = scenario.run(masters(), [cell(0, card_number="BT18-061"), cell(1)], {})
    rejected = [c for c in result["candidates"] if c["candidate_snapshot"]["card_number"] == "BT18-051"]
    assert rejected and rejected[0]["hard_rejected"] is True


def test_a_bracketed_suffix_on_the_stored_name_is_not_a_conflict():
    """Phone test 6 Dec 2026: P-040 is stored as "Kaido (Event Pack Vol. 9)"; the read "Kaido"
    made a false conflict that put P-010 Kaido (one digit away) ahead of P-040."""
    read = observation(game="One Piece", name_guess="Kaido", card_number="P-040", card_number_confidence=0.95)
    items = [{"provider_id": "P-040", "base_card_id": "P-040", "name": "Kaido (Event Pack Vol. 9)"},
             {"provider_id": "P-010", "base_card_id": "P-010", "name": "Kaido"}]
    assert engine.number_name_conflict(read, items) == []
    # A genuinely different name on the read number still raises the conflict.
    items[0]["name"] = "Monkey.D.Luffy (Event Pack Vol. 9)"
    assert [item["provider_id"] for item in engine.number_name_conflict(read, items)] == ["P-010"]
