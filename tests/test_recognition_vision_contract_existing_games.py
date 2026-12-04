"""Plan 23 WP-S review finding: the vision prompt and answer schema changed for
every scan (a ``set_code`` field, Magic added to the game list). This proves the
change is additive for Pokémon, One Piece and Dragon Ball:

* the answer schema only gains ``set_code``/``set_code_confidence`` and one
  game choice; every field it had on ``main`` is defined exactly as before;
* the prompt only gains lines; the one paragraph it rewrites is the supported
  games list, which now also names Magic; every other line is unchanged;
* the engine never reads ``set_code`` for these games, so whatever the model
  writes there cannot change their candidates, scores or decision;
* an answer without the new fields still parses.

``tests/fixtures/plan23_vision_contract_before.json`` is the prompt and schema
of unchanged ``main`` (75f826c5), captured from its recognition_vision.py.

Not proven here (needs a live evaluation with real photos): whether the longer
prompt changes what the model writes in the fields these games do use.
"""
import difflib
import json
from pathlib import Path

import pytest

from app import recognition_r2_reference as scan
from app.recognition_games import SYSTEM_BY_GAME
from app.recognition_vision import LATER_OBSERVATION_FIELDS, OBSERVATION_SCHEMA, VISION_INSTRUCTIONS, RecognitionObservation

import plan23_resolver_scenarios as before

BEFORE = json.loads((Path(__file__).parent / "fixtures" / "plan23_vision_contract_before.json").read_text(encoding="utf-8"))
# Fields added after the fixture are declared in recognition_vision.LATER_OBSERVATION_FIELDS;
# each must parse when absent (see the last test) and is not read for card identity.
NEW_FIELDS = {"set_code", "set_code_confidence", *LATER_OBSERVATION_FIELDS}


def test_schema_only_gains_the_set_code_fields_and_the_magic_game_choice():
    old, new = BEFORE["schema"], OBSERVATION_SCHEMA
    assert {key: value for key, value in old.items() if key not in {"properties", "required"}} == \
        {key: value for key, value in new.items() if key not in {"properties", "required"}}
    assert set(new["properties"]) - set(old["properties"]) == NEW_FIELDS
    assert set(old["properties"]) <= set(new["properties"]), "no field was removed"
    for field, definition in old["properties"].items():
        if field == "game":
            continue
        assert new["properties"][field] == definition, field
    old_games, new_games = old["properties"]["game"]["enum"], new["properties"]["game"]["enum"]
    assert [game for game in new_games if game != "Magic: The Gathering"] == old_games
    assert {key: value for key, value in new["properties"]["game"].items() if key != "enum"} == \
        {key: value for key, value in old["properties"]["game"].items() if key != "enum"}
    assert set(new["required"]) - set(old["required"]) == NEW_FIELDS
    assert set(old["required"]) <= set(new["required"])


def _changed_lines():
    old, new = BEFORE["instructions"].splitlines(), VISION_INSTRUCTIONS.splitlines()
    removed, added = [], []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(a=old, b=new, autojunk=False).get_opcodes():
        if tag in {"replace", "delete"}:
            removed.extend(old[i1:i2])
        if tag in {"replace", "insert"}:
            added.extend(new[j1:j2])
    return removed, added


def test_prompt_only_rewrites_the_supported_games_paragraph_and_adds_set_code_lines():
    removed, added = _changed_lines()
    words = lambda lines: " ".join(" ".join(lines).split())
    # Removed: only the three lines of the old supported-games list.
    assert len(removed) == 3 and removed[0].startswith("Supported game lines:")
    assert "Distinguish game lines from visible logos" in removed[-1]
    # Its replacement is the same list with Magic: The Gathering appended.
    paragraph = [line for line in added if line.startswith("Supported game lines:")]
    assert len(paragraph) == 1
    assert words(paragraph).replace(", Disney Lorcana and Magic: The Gathering.", " and Disney Lorcana.") == words(removed)
    # Everything else added is guidance about set_code and Magic only.
    extra = [line for line in added if line not in paragraph]
    assert extra and "set_code is the short set/expansion code printed on the card" in words(extra)
    assert "For Magic: The Gathering, transcribe the printed collector number" in words(extra)
    for game in ("Pokemon", "Pokémon", "One Piece", "Dragon Ball", "Yu-Gi-Oh!", "Lorcana", "Riftbound", "Naruto"):
        assert game not in words(extra), game


def test_every_existing_game_instruction_line_is_still_in_the_prompt():
    for line in BEFORE["instructions"].splitlines():
        if any(game in line for game in ("Pokemon", "Pokémon", "One Piece", "Dragon Ball")) \
                and "Supported game lines" not in line and "Super Fusion World, Naruto" not in line:
            assert line in VISION_INSTRUCTIONS, line


EXISTING = {
    "Pokemon": (before.pokemon_observation, before.pokemon_candidate),
    "One Piece": (before.observation, before.candidate),
    "Dragon Ball Super Masters": (
        lambda **o: before.observation(**{"game": "Dragon Ball Super Masters", "card_number": "BT1-111", **o}),
        lambda index=0, **o: before.candidate(index, **{"game": "Dragon Ball Super Masters",
                                              "system_code": "DRAGON_BALL_SUPER_MASTERS", "card_number": "BT1-111", **o})),
    "Dragon Ball Super Fusion World": (
        lambda **o: before.observation(**{"game": "Dragon Ball Super Fusion World", "card_number": "FB01-001", **o}),
        lambda index=0, **o: before.candidate(index, **{"game": "Dragon Ball Super Fusion World",
                                              "system_code": "DRAGON_BALL_SUPER_FUSION_WORLD", "card_number": "FB01-001", **o})),
}


@pytest.mark.parametrize("game", sorted(EXISTING))
@pytest.mark.parametrize("set_code,confidence", [("MH2", 0.99), ("OP05", 0.99), ("ZZZ", 0.2), ("", 0.0)])
def test_set_code_cannot_change_an_existing_games_result(game, set_code, confidence):
    observe, card = EXISTING[game]
    cases = [
        ([card()], {}),
        ([card(0), card(1, variant="Parallel Foil")], {}),
        ([card(card_number="X-000")], {}),
        ([], {"provider_evidence": [before.provider_row()]}),
        ([], {}),
    ]
    for candidates, options in cases:
        plain = before.run(observe(), candidates, options)
        with_code = before.run(observe(set_code=set_code, set_code_confidence=confidence), candidates, options)
        assert with_code == plain, (game, set_code)
    # And no storage-catalogue lookup happens for these games at all.
    assert scan.storage_reference_available(SYSTEM_BY_GAME[game]) is False


def test_an_answer_without_the_new_fields_still_parses_to_the_same_engine_fields():
    full = before.pokemon_observation(set_code="", set_code_confidence=0.0)
    answer = full.model_dump()
    for field in NEW_FIELDS:
        answer.pop(field)
    parsed = RecognitionObservation.model_validate(answer)
    assert parsed.model_dump() == full.model_dump()
    assert (parsed.set_code, parsed.set_code_confidence) == ("", 0.0)
