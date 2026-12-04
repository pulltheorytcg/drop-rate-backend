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
