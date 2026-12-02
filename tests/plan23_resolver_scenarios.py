"""Fixed Pokémon and One Piece resolver scenarios for plan 23 WP-S.

Used twice: once against unchanged ``main`` (c1ee956) to write
tests/fixtures/plan23_resolver_pokemon_one_piece_before.json, and by
tests/test_recognition_storage_reference.py to prove those two games resolve
exactly as before. Run as a script to print the capture:

    PYTHONPATH=backend:tests python tests/plan23_resolver_scenarios.py
"""
from __future__ import annotations

import json
from uuid import UUID

from app.recognition_engine import resolve_candidates
from app.recognition_vision import RecognitionObservation

IDS = [UUID(int=number) for number in range(1, 9)]


def observation(**overrides) -> RecognitionObservation:
    values = {
        "game": "One Piece", "game_confidence": 0.99,
        "language": "Japanese", "language_confidence": 0.99,
        "name_guess": "Monkey D. Luffy", "name_confidence": 0.98,
        "set_name_guess": "Awakening of the New Era", "set_name_confidence": 0.95,
        "card_number": "OP05-119", "card_number_confidence": 0.99,
        "cost": 10, "cost_confidence": 0.90, "power": 12000, "power_confidence": 0.90,
        "colors": ["Purple"], "colors_confidence": 0.90,
        "attributes": ["Strike"], "attributes_confidence": 0.90,
        "traits": ["Straw Hat Crew"], "traits_confidence": 0.90,
        "effect_text": "Example visible effect text.", "effect_confidence": 0.80,
        "rarity_text": "SEC", "rarity_confidence": 0.95,
        "card_type_text": "Character", "card_type_confidence": 0.95,
        "art_treatment_text": "Base", "art_treatment_confidence": 0.95,
        "finish_text": "Foil", "finish_confidence": 0.85,
        "visible_markers": [], "ocr_lines": ["OP05-119", "SEC"],
        "image_quality": "GOOD", "counterfeit_concerns": [], "notes": [],
    }
    values.update(overrides)
    return RecognitionObservation(**values)


def candidate(index=0, **overrides) -> dict:
    value = {
        "catalogue_id": IDS[index], "game": "One Piece", "name": "Monkey D. Luffy",
        "set_name": "Awakening of the New Era", "card_number": "OP05-119", "variant": "Foil",
        "rarity": "SEC", "language": "Japanese", "system_code": "ONE_PIECE_CARD_GAME",
        "identity_status": "LEGACY_UNREVIEWED", "printing_key": f"legacy:{index}",
        "printing_identity_status": "LEGACY_UNREVIEWED",
        "taxonomy": [
            {"dimension_code": "RARITY", "value_code": "SEC", "display_name": "Secret Rare"},
            {"dimension_code": "CARD_TYPE", "value_code": "CHARACTER", "display_name": "Character"},
            {"dimension_code": "ART_TREATMENT", "value_code": "BASE", "display_name": "Base"},
            {"dimension_code": "FINISH", "value_code": "FOIL", "display_name": "Foil"},
        ],
        "provider_mappings": [], "reference_image_url": None, "source_provider": None,
        "provider_asset_id": None, "media_language": None, "inventory_languages": ["Japanese"],
        "max_known_value_minor": 10_000, "has_graded_copy": False, "visual_similarity": None,
    }
    value.update(overrides)
    return value


def pokemon_observation(**overrides) -> RecognitionObservation:
    return observation(**{
        "game": "Pokemon", "language": "English", "name_guess": "Charizard ex",
        "set_name_guess": "Obsidian Flames", "card_number": "125/197", "rarity_text": "Double Rare",
        "card_type_text": "Pokemon", "art_treatment_text": "", "art_treatment_confidence": 0.0,
        "finish_text": "Holofoil", "finish_confidence": 0.95, "ocr_lines": ["125/197"], **overrides})


def pokemon_candidate(index=0, **overrides) -> dict:
    return candidate(index, **{
        "game": "Pokemon", "name": "Charizard ex", "set_name": "Obsidian Flames",
        "card_number": "125/197", "variant": "Holofoil", "rarity": "Double Rare", "language": "English",
        "system_code": "POKEMON_TCG", "inventory_languages": ["English"],
        "taxonomy": [
            {"dimension_code": "RARITY", "value_code": "DOUBLE_RARE", "display_name": "Double Rare"},
            {"dimension_code": "CARD_TYPE", "value_code": "POKEMON", "display_name": "Pokemon"},
            {"dimension_code": "FINISH", "value_code": "HOLOFOIL", "display_name": "Holofoil"},
        ], **overrides})


def provider_row(provider_id="OP05-119_p9") -> dict:
    return {"provider": "Punk Records", "provider_id": provider_id, "base_card_id": "OP05-119",
            "name": "Monkey D. Luffy", "rarity": "SEC", "card_type": "Character", "language": "Japanese",
            "art_treatment": "Parallel", "identity_score": 0.95, "identity_evidence_weight": 0.6,
            "non_number_identity_score": 0.93, "non_number_evidence_weight": 0.5,
            "retrieval_score": 0.9, "visual_similarity": 0.93}


def scenarios() -> dict:
    return {
        "one_piece_exact": (observation(), [candidate()], {}),
        "one_piece_two_same_number": (observation(), [candidate(0), candidate(1, variant="Parallel Foil")], {}),
        "one_piece_language_mismatch": (observation(), [candidate(language="English", inventory_languages=["English"])], {}),
        "one_piece_number_mismatch": (observation(), [candidate(card_number="OP05-118")], {}),
        "one_piece_no_candidates": (observation(), [], {}),
        "one_piece_provider_only": (observation(), [], {"provider_evidence": [provider_row()]}),
        "one_piece_provider_challenger": (observation(), [candidate()], {"provider_evidence": [provider_row()]}),
        "one_piece_high_value": (observation(), [candidate(max_known_value_minor=90_000)], {}),
        "one_piece_graded": (observation(), [candidate()], {"inventory_context": {"grading_company": "PSA", "grade": "10"}}),
        "one_piece_poor_image": (observation(image_quality="POOR"), [candidate()], {}),
        "one_piece_low_game_confidence": (observation(game_confidence=0.6), [candidate()], {}),
        "pokemon_exact": (pokemon_observation(), [pokemon_candidate()], {}),
        "pokemon_finish_unresolved": (pokemon_observation(finish_text="", finish_confidence=0.0), [pokemon_candidate()], {}),
        "pokemon_finish_conflict": (pokemon_observation(finish_text="Reverse Holofoil"), [pokemon_candidate()], {}),
        "pokemon_set_conflict": (pokemon_observation(set_name_guess="Paldea Evolved"), [pokemon_candidate()], {}),
        "pokemon_two_finishes": (pokemon_observation(), [pokemon_candidate(0), pokemon_candidate(1, variant="Reverse Holofoil",
            taxonomy=[{"dimension_code": "FINISH", "value_code": "REVERSE_HOLOFOIL", "display_name": "Reverse Holofoil"}])], {}),
        "pokemon_no_candidates": (pokemon_observation(), [], {}),
    }


def run(obs, candidates, options) -> dict:
    result = resolve_candidates(
        obs, candidates, provider_evidence=options.get("provider_evidence", []),
        exact_threshold=0.82, min_margin=0.10, high_value_review_minor=50_000,
        inventory_context=options.get("inventory_context"))
    return json.loads(json.dumps(result, default=str, sort_keys=True))


def capture() -> dict:
    return {name: run(*scenario) for name, scenario in scenarios().items()}


if __name__ == "__main__":
    print(json.dumps(capture(), indent=1, sort_keys=True))
