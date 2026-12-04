"""One Piece DON!! cards take their language from what is printed (plan 24-F, F5 item 2).

2 Dec 2026: six Japanese DON!! cards were added as the English "DON!! Card
(Egghead)" row. The reader said "English" at 0.99 although its own OCR lines
held the katakana ドン!!; Japanese DON!! cards also print "DON!! CARD" and the
turn bonus in English, and have no card number. These are the near misses.
"""
from __future__ import annotations

from pathlib import Path

from app.recognition_engine import score_candidate
from tests.test_recognition_engine import observation

ROOT = Path(__file__).resolve().parents[1]


def don(**overrides):
    values = dict(
        language="English", language_confidence=0.99, name_guess="DON!! CARD", name_english_guess="DON!! CARD",
        name_confidence=0.99, card_type_text="DON!! CARD", card_number="", card_number_confidence=0.0,
        set_name_guess="", set_name_confidence=0.0, rarity_text="", rarity_confidence=0.0,
        cost=None, cost_confidence=0.0, power=None, power_confidence=0.0, colors=[], colors_confidence=0.0,
        attributes=[], attributes_confidence=0.0, traits=[], traits_confidence=0.0,
        effect_text="Your Turn +1000", art_treatment_text="", art_treatment_confidence=0.0,
        finish_text="", finish_confidence=0.0, ocr_lines=["DON!! CARD", "Your Turn +1000", "BANDAI MADE IN JAPAN"],
    )
    values.update(overrides)
    return observation(**values)


ENGLISH_DON_ROW = {"system_code": "ONE_PIECE_CARD_GAME", "name": "DON!! Card (Egghead)", "set_name": "The Azure Sea's Seven",
                   "card_number": None, "rarity": "DON!!", "language": "English"}


def test_japanese_don_card_with_katakana_is_japanese_even_when_the_reader_says_english():
    # Exactly the 2 Dec reading (run 264d1f6f…): ドン!! printed, language "English" 0.99.
    seen = don(ocr_lines=["ドン!!", "DON!! CARD", "Your Turn +1000"])
    assert seen.language == "Japanese" and seen.language_confidence >= 0.9
    assert "language mismatch" in score_candidate(seen, ENGLISH_DON_ROW)["rejection_reasons"]


def test_katakana_in_the_name_alone_is_enough():
    seen = don(name_guess="ドン!!カード", card_type_text="", ocr_lines=["Your Turn +1000"])
    assert seen.language == "Japanese"


def test_english_don_card_with_the_printed_en_mark_stays_english_and_can_match():
    # The one genuine English card of 2 Dec (run a80d5a1a…) printed "EN".
    seen = don(ocr_lines=['"HAWK-EYE" MIHAWK', "DON!! CARD", "Your Turn +1000", "BANDAI MADE IN JAPAN", "EN"])
    assert seen.language == "English" and seen.language_confidence == 0.99
    assert "language mismatch" not in score_candidate(seen, ENGLISH_DON_ROW)["rejection_reasons"]


def test_no_printed_language_evidence_means_unknown_and_never_an_english_row():
    seen = don()
    assert seen.language == "Unknown" and seen.language_confidence == 0.0
    assert "language mismatch" in score_candidate(seen, ENGLISH_DON_ROW)["rejection_reasons"]


def test_both_marks_is_contradictory_and_unknown():
    seen = don(ocr_lines=["ドン!!", "DON!! CARD", "EN"])
    assert seen.language == "Unknown"


def test_ordinary_cards_are_untouched_even_when_their_effect_text_mentions_don():
    # 3 Dec Japanese characters whose effect text says ドン!! keep their reading.
    franky = observation(name_guess="フランキー", card_type_text="CHARACTER", language="Japanese",
                         ocr_lines=["ドン!!−2", "CHARACTER", "フランキー", "OP09-072"])
    assert franky.language == "Japanese" and franky.language_confidence == 0.99
    english = observation(name_guess="Franky", card_type_text="CHARACTER", language="English",
                          ocr_lines=["DON!! -2", "CHARACTER", "Franky", "OP09-072"])
    assert english.language == "English" and english.language_confidence == 0.99


def test_other_games_are_untouched():
    other = observation(game="Pokemon", name_guess="DON!! CARD", card_type_text="DON!! CARD", language="English",
                        ocr_lines=["ドン!!"])
    assert other.language == "English"


def test_scanner_titles_a_suggestion_with_the_scan_translation_only_for_the_same_printed_name():
    source = (ROOT / "backend/app/static/scanner-flow.js").read_text(encoding="utf-8")
    assert "samePrintedName(candidate.name) !== samePrintedName(observed.name_guess)" in source
