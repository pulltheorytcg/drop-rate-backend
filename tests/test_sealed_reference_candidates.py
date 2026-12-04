"""Sealed products found from the stored sealed references (scan test 4 Dec 2026).

A One Piece tin showed only its artwork (Portgas D. Ace), no product code or
name, and came back NO_MATCH while tcg.reference_sealed_products held 44 One
Piece tins with pictures. These checks pin the fix: the reader names the
artwork subject, the stored references become retrieval-only candidates of the
read sealed type, and the result carries the reference picture.
"""
from __future__ import annotations

import asyncio

from app import recognition_sealed as sealed
from app.recognition_vision import OBSERVATION_SCHEMA, VISION_INSTRUCTIONS, RecognitionObservation


def observation(**overrides) -> RecognitionObservation:
    values = {
        "object_type": "SEALED_PRODUCT", "object_type_confidence": 0.99, "sealed_product_type": "TIN",
        "sealed_product_type_confidence": 0.99, "product_code": "", "product_code_confidence": 0,
        "art_subject": "Portgas D. Ace", "art_subject_confidence": 0.9,
        "game": "One Piece", "game_confidence": 0.98, "language": "English", "language_confidence": 0.99,
        "name_guess": "", "name_confidence": 0, "set_name_guess": "", "set_name_confidence": 0,
        "card_number": "", "card_number_confidence": 0, "cost": None, "cost_confidence": 0, "power": None,
        "power_confidence": 0, "colors": [], "colors_confidence": 0, "attributes": [], "attributes_confidence": 0,
        "traits": [], "traits_confidence": 0, "effect_text": "", "effect_confidence": 0, "rarity_text": "",
        "rarity_confidence": 0, "card_type_text": "", "card_type_confidence": 0, "art_treatment_text": "",
        "art_treatment_confidence": 0, "finish_text": "", "finish_confidence": 0, "visible_markers": [],
        "ocr_lines": ["ONE PIECE", "CARD GAME"], "image_quality": "GOOD", "counterfeit_concerns": [], "notes": [],
    }
    return RecognitionObservation.model_validate({**values, **overrides})


def ref(provider_id: str, name: str, product_type: str = "TIN") -> dict:
    return {"provider": "CardTrader", "provider_id": provider_id, "name": name, "product_type": product_type,
            "language": "Unknown", "image_url": f"https://cardtrader.com/uploads/blueprints/image/{provider_id}/x.jpg",
            "source_url": "https://www.cardtrader.com/", "set_id": "s"}


STORED = [
    ref("376529", "Mini-tin Pack Set Vol.2 · Portgas D. Ace | TS-02"),
    ref("364836", "Mini-tin Pack Set Vol.2 · Portgas.D.Ace | TS-02"),
    ref("376530", "Empty Mini-tin Pack Set Vol.2 · Portgas D. Ace | Empty Tin"),
    ref("367349", "Mini-tin Pack Set Vol.2 · Nico Robin | Lilac Tin"),
    ref("398994", "Mini Tin Pack Set Vol.2 Display · 12 Tins | Asian Exclusive TS-02", "SEALED_PRODUCT"),
    ref("111111", "Romance Dawn Booster Box", "BOOSTER_BOX"),
]


class Rows:
    def __init__(self, rows):
        self.rows, self.calls = rows, []

    async def fetch(self, sql, *args):
        self.calls.append(args)
        return self.rows


def test_the_reader_names_the_artwork_subject_of_sealed_packaging():
    assert {"art_subject", "art_subject_confidence"} <= set(OBSERVATION_SCHEMA["required"])
    assert "art_subject" in VISION_INSTRUCTIONS
    assert observation(art_subject="  Portgas   D. Ace ").art_subject == "Portgas D. Ace"


def test_tonights_tin_finds_the_ace_tins_of_its_type_with_their_pictures():
    connection = Rows(STORED)
    rows = asyncio.run(sealed.load_reference_sealed_candidates(connection, observation()))
    assert connection.calls == [("ONE_PIECE_CARD_GAME",)]
    assert {row["provider_id"] for row in rows} == {"376529", "364836", "376530"}
    assert all(row["image_url"].startswith("https://cardtrader.com/") and row["retrieval_only"] for row in rows)
    assert all(row["sealed_product_type"] == "TIN" for row in rows)       # the 12-tin display is not a tin


def test_nothing_is_loaded_without_subject_code_or_name_and_unsure_subjects_do_not_count():
    connection = Rows(STORED)
    assert asyncio.run(sealed.load_reference_sealed_candidates(connection, observation(art_subject=""))) == []
    assert asyncio.run(sealed.load_reference_sealed_candidates(
        connection, observation(art_subject_confidence=0.2))) == []
    assert connection.calls == []


def test_the_result_is_a_review_with_the_reference_picture_never_an_exact_answer():
    rows = asyncio.run(sealed.load_reference_sealed_candidates(Rows(STORED), observation()))
    merged = sealed.merge_provider_rows([dict(rows[0], retrieval_score=0.9)], rows)
    assert len(merged) == len(rows)                                         # live row wins, no duplicate
    resolved = sealed.resolve_sealed_candidates(observation(), [], provider_rows=merged)
    assert resolved["decision"] == "NEEDS_REVIEW"
    top = resolved["top"]
    assert "Portgas" in top["candidate_snapshot"]["name"]
    assert top["candidate_snapshot"]["image_url"].startswith("https://cardtrader.com/")
    assert top["signals"]["identity_verified"] is False


def test_subject_match_ignores_punctuation_and_packaging_words():
    assert sealed.subject_match("Portgas D. Ace", "Mini-tin Pack Set Vol.2 · Portgas.D.Ace | TS-02") == 1.0
    assert sealed.subject_match("Portgas D. Ace", "Mini-tin Pack Set Vol.2 · Nico Robin | Lilac Tin") == 0.0
    assert sealed.subject_match("", "anything") == 0.0
