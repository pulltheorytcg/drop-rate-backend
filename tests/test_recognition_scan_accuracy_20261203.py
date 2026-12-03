"""3 Dec 2026 scan review: name gate, set-total misreads, reference links, Pocket, ties.

docs/RECOGNITION_SCAN_ACCURACY_20261203.md explains each rule and the replay
of the 2 Dec scans (46 -> 86 of 92 answered scans suggested the kept card).
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from uuid import uuid4

import pytest

from app import recognition
from app.recognition_engine import (
    CATALOGUE_NUMBER_KEY_SQL,
    _name_agreement,
    _provider_identity_fingerprint,
    _set_total_only_mismatch,
    candidate_display_order,
    catalogue_number_key,
    load_catalogue_candidates,
    resolve_candidates,
    score_candidate,
)
from app.reference_applicability import digital_reference_sql, is_digital_pocket
from app.reference_library import POCKET_EXCLUSION_SQL, reference_candidates
from app.recognition_vision import RecognitionObservation

ROOT = Path(__file__).parents[1]
APP = ROOT / "backend" / "app"
SCRIPTS = ROOT / "backend" / "scripts"


BASE = {
    "set_name_guess": "", "set_name_confidence": 0.0, "cost": None, "cost_confidence": 0.0,
    "power": None, "power_confidence": 0.0, "colors": [], "colors_confidence": 0.0,
    "attributes": [], "attributes_confidence": 0.0, "traits": [], "traits_confidence": 0.0,
    "effect_text": "", "effect_confidence": 0.0, "visible_markers": [], "ocr_lines": [],
    "counterfeit_concerns": [], "notes": [], "rarity_text": "", "rarity_confidence": 0.0,
    "card_type_text": "", "card_type_confidence": 0.0, "finish_text": "", "finish_confidence": 0.0,
}


def pokemon(**overrides) -> RecognitionObservation:
    values = {**BASE,
        "game": "Pokemon", "game_confidence": 0.99, "language": "English",
        "language_confidence": 0.99, "name_guess": "Bronzong", "name_confidence": 0.99,
        "card_number": "064/094", "card_number_confidence": 0.96, "set_code": "PFL",
        "set_code_confidence": 0.9, "rarity_text": "", "rarity_confidence": 0.0,
        "card_type_text": "STAGE 1", "card_type_confidence": 0.99, "finish_text": "",
        "finish_confidence": 0.0, "art_treatment_text": "", "art_treatment_confidence": 0.0,
        "image_quality": "GOOD",
    }
    values.update(overrides)
    return RecognitionObservation.model_validate(values)


def one_piece(**overrides) -> RecognitionObservation:
    values = {**BASE,
        "game": "One Piece", "game_confidence": 0.99, "language": "English",
        "language_confidence": 0.99, "name_guess": "Perona", "name_confidence": 0.99,
        "card_number": "OP14-033", "card_number_confidence": 0.99,
        "art_treatment_text": "", "art_treatment_confidence": 0.0, "image_quality": "GOOD",
    }
    values.update(overrides)
    return RecognitionObservation.model_validate(values)


def catalogue(name: str, number: str, **extra) -> dict:
    row = {"catalogue_id": uuid4(), "system_code": "POKEMON_TCG", "game": "Pokemon", "name": name,
           "set_name": extra.pop("set_name", "Some Set"), "card_number": number,
           "language": "English", "provider_mappings": [], "taxonomy": []}
    row.update(extra)
    return row


def resolve(observation, rows=(), evidence=()):
    return resolve_candidates(observation, list(rows), provider_evidence=list(evidence),
                              exact_threshold=0.82, min_margin=0.10, high_value_review_minor=50_000)


def provider(provider_name: str, provider_id: str, name: str, number: str, **extra) -> dict:
    row = {"provider": provider_name, "provider_id": provider_id, "name": name, "base_card_id": number,
           "language": "English", "identity_score": 0.98, "identity_evidence_weight": 0.6,
           "non_number_identity_score": 0.97, "non_number_evidence_weight": 0.3,
           "visual_similarity": 0.6}
    row.update(extra)
    return row


# --- name gate ---------------------------------------------------------------

def test_a_confidently_read_different_name_rules_a_card_out():
    scored = score_candidate(pokemon(card_number="064/094"), catalogue("Sandile", "064/094"))
    assert scored["hard_rejected"] and "name mismatch" in scored["rejection_reasons"]


def test_an_unsure_name_reading_never_rules_a_card_out():
    scored = score_candidate(pokemon(card_number="064/094", name_confidence=0.6),
                             catalogue("Sandile", "064/094"))
    assert "name mismatch" not in scored["rejection_reasons"]


def test_names_in_different_scripts_are_not_compared():
    observation = one_piece(name_guess="トニートニー・チョッパー", language="Japanese")
    assert _name_agreement(observation, "Tony Tony.Chopper") is None
    english = one_piece(name_guess="トニートニー・チョッパー", name_english_guess="Tony Tony.Chopper",
                        name_english_confidence=0.95)
    assert _name_agreement(english, "Tony Tony.Chopper") >= 0.9


@pytest.mark.parametrize("observed,catalogued", [
    ("Sabo", "Sabo - OP04-083 (Reprint)"), ("DON!!", "DON!! Card (Egghead)"),
    ("Mega Darkrai ex", "Mega Darkrai ex"), ("Shadowy Energy", "Shadowy Darkness Energy"),
])
def test_same_card_spelt_differently_is_not_a_conflict(observed, catalogued):
    scored = score_candidate(one_piece(name_guess=observed, card_number="OP04-083"),
                             {**catalogue(catalogued, "OP04-083"), "system_code": "ONE_PIECE_CARD_GAME"})
    assert "name mismatch" not in scored["rejection_reasons"]


def test_provider_rows_with_another_name_are_not_offered():
    result = resolve(pokemon(), evidence=[
        provider("TCGdex", "me02-064", "Sandile", "064/094"),
        provider("TCGdex", "me05-064", "Bronzong", "064/84", identity_score=0.7),
    ])
    rows = {row["provider_id"]: row for row in result["candidates"]}
    assert rows["me02-064"]["hard_rejected"] and rows["me02-064"]["rejection_reasons"] == ["name mismatch"]
    assert result["top"]["provider_id"] == "me05-064"


def test_no_offer_at_all_when_every_row_has_another_name():
    result = resolve(pokemon(), evidence=[provider("TCGdex", "me02-064", "Sandile", "064/094")])
    assert result["decision"] == "NO_MATCH" and result["top"] is None


# --- set total misread ("064/094" for a printed "064/084") ---------------------

def test_set_total_only_mismatch():
    assert _set_total_only_mismatch("064/094", "064/84")
    assert not _set_total_only_mismatch("064/084", "064/84")      # same number
    assert not _set_total_only_mismatch("063/094", "064/84")      # other card
    assert not _set_total_only_mismatch("OP14-033", "OP14-034")


def test_set_total_misread_keeps_the_named_card_for_review_never_exact():
    right = catalogue("Bronzong", "064/84", set_name="Pitch Black")
    result = resolve(pokemon(finish_text="Holofoil", finish_confidence=0.99), [right])
    assert result["top"]["catalogue_id"] == right["catalogue_id"]
    signal = result["top"]["signals"]["card_number"]
    assert signal["source"] == "set_total_conflict" and signal["ocr_conflict"]
    assert result["decision"] == "NEEDS_REVIEW" and "OCR_CARD_NUMBER_CONFLICT" in result["risk_flags"]


def test_set_total_misread_with_another_name_is_still_rejected():
    scored = score_candidate(pokemon(), catalogue("Sandile", "064/84"))
    assert "collector number mismatch" in scored["rejection_reasons"]


def test_an_exact_number_still_beats_a_set_total_match():
    exact = catalogue("Litwick", "036/086", set_name="White Flare")
    total = catalogue("Litwick", "036/84", set_name="Pitch Black")
    result = resolve(pokemon(name_guess="Litwick", card_number="036/086"), [total, exact])
    assert result["top"]["catalogue_id"] == exact["catalogue_id"]


def test_provider_fingerprint_gives_part_credit_for_a_set_total_misread():
    observation = pokemon()
    exact = _provider_identity_fingerprint(observation, {"name": "Bronzong", "base_card_id": "064/094"})
    total = _provider_identity_fingerprint(observation, {"name": "Bronzong", "base_card_id": "064/84"})
    other = _provider_identity_fingerprint(observation, {"name": "Bronzong", "base_card_id": "012/84"})
    assert exact["identity_matches"]["card_number"] == 1.0
    assert total["identity_matches"]["card_number"] == 0.75
    assert other["identity_matches"]["card_number"] == 0.0
    assert exact["identity_score"] > total["identity_score"] > other["identity_score"]


# --- catalogue number lookup -------------------------------------------------

@pytest.mark.parametrize("left,right,same", [
    ("050/084", "050/84", True), ("OP14-033", "OP14-033", True), ("op14 033", "OP14-033", True),
    ("1/2", "12", False), ("SV001", "SV1", True), ("050/084", "051/84", False),
])
def test_catalogue_number_key(left, right, same):
    assert (catalogue_number_key(left) == catalogue_number_key(right)) is same


class FetchOnly:
    def __init__(self):
        self.calls = []

    async def fetch(self, sql, *args):
        self.calls.append((sql, args))
        return []


@pytest.mark.asyncio
async def test_catalogue_lookup_compares_padding_free_numbers_and_reads_reference_links():
    connection = FetchOnly()
    await load_catalogue_candidates(connection, pokemon(card_number="050/084", name_guess=""))
    sql, args = connection.calls[0]
    assert CATALOGUE_NUMBER_KEY_SQL in sql and "50/84" in args
    assert "'HUMAN_SELECTED_REFERENCE'" in sql and "human_selected_provider" in sql


# --- a card a seller confirmed from a reference printing ------------------------

def test_reference_confirmed_card_is_not_offered_twice():
    linked = catalogue("Bronzong", "064/84", set_name="Pitch Black",
                       human_selected_provider={"provider": "TCGdex", "provider_id": "me05-064",
                                                "language": "English"})
    result = resolve(pokemon(card_number="064/084"), [linked],
                     [provider("TCGdex", "me05-064", "Bronzong", "064/84", library_reference=True)])
    assert [row.get("provider_id") for row in result["candidates"] if row["source_kind"] == "PROVIDER"] == []
    assert result["top"]["catalogue_id"] == linked["catalogue_id"]
    assert "UNMAPPED_PROVIDER_CHALLENGER" not in result["risk_flags"]


def test_reference_link_is_never_exact_printing_evidence():
    linked = catalogue("Bronzong", "064/84", human_selected_provider=json.dumps(
        {"provider": "TCGdex", "provider_id": "me05-064"}))
    scored = score_candidate(pokemon(card_number="064/084"), linked, provider_evidence=[
        provider("TCGdex", "me05-064", "Bronzong", "064/84")])
    assert scored["signals"]["provider_print"]["match"] == 0.0


# --- ties between rows for the same card --------------------------------------------

def test_card_list_row_is_offered_before_a_marketplace_listing_of_the_same_card():
    result = resolve(one_piece(), evidence=[
        provider("CardTrader", "363187", "Perona", "OP14-033", identity_score=1.0),
        provider("Punk Records", "OP14-033", "Perona", "OP14-033", identity_score=0.97),
    ])
    assert result["top"]["provider"] == "Punk Records"
    listing = next(row for row in result["candidates"] if row["provider"] == "CardTrader")
    assert listing["signals"]["provider"]["market_twin"]["provider_id"] == "OP14-033"
    ordered = sorted(result["candidates"], key=candidate_display_order)
    assert ordered[0]["provider"] == "Punk Records"


def test_a_clearly_better_marketplace_listing_keeps_its_place():
    result = resolve(one_piece(), evidence=[
        provider("CardTrader", "363187", "Perona", "OP14-033", identity_score=1.0),
        provider("Punk Records", "OP14-033", "Perona", "OP14-033", identity_score=0.80,
                 non_number_identity_score=0.5),
    ])
    assert result["top"]["provider"] == "CardTrader"


def test_on_an_exact_tie_base_art_is_listed_before_a_parallel_the_photo_does_not_show():
    result = resolve(one_piece(card_number="EB04-012", name_guess="Kikunojo"), evidence=[
        provider("Punk Records", "EB04-012_p1", "Kikunojo", "EB04-012", art_treatment="Parallel"),
        provider("Punk Records", "EB04-012", "Kikunojo", "EB04-012", art_treatment="Base"),
    ])
    assert result["top"]["provider_id"] == "EB04-012"
    shown = one_piece(card_number="EB04-012", name_guess="Kikunojo", art_treatment_text="Parallel",
                      art_treatment_confidence=0.95)
    result = resolve(shown, evidence=[
        provider("Punk Records", "EB04-012_p1", "Kikunojo", "EB04-012", art_treatment="Parallel"),
        provider("Punk Records", "EB04-012", "Kikunojo", "EB04-012", art_treatment="Base"),
    ])
    assert result["top"]["provider_id"] == "EB04-012"  # alphabetical, as before: no special order


# --- TCG Pocket is digital ---------------------------------------------------------

def test_pocket_printings_are_recognised_by_set_id_and_title():
    assert is_digital_pocket("TCGdex", "POKEMON_TCG", "English", "A3", "Celestial Guardians")
    assert not is_digital_pocket("TCGdex", "POKEMON_TCG", "English", "A3", "Some Other Set")
    assert not is_digital_pocket("TCGdex", "POKEMON_TCG", "Japanese", "BW1a", "ブラックコレクション")
    assert not is_digital_pocket("TCGdex", "POKEMON_TCG", "English", "me05", "Pitch Black")
    assert digital_reference_sql("r", "s").startswith("(r.provider='TCGdex'")
    with pytest.raises(ValueError):
        digital_reference_sql("r;drop", "s")


@pytest.mark.asyncio
async def test_reference_library_lookup_excludes_pocket():
    connection = FetchOnly()
    await reference_candidates(connection, pokemon())
    sql = connection.calls[0][0]
    assert "and not " + POCKET_EXCLUSION_SQL in sql
    assert "(c.set_id,s.name) in (('A1','Genetic Apex')" in POCKET_EXCLUSION_SQL


def test_scan_drops_pocket_rows_from_every_evidence_source():
    source = (APP / "recognition.py").read_text(encoding="utf-8")
    merge = source[source.index("for source_item in [*library_items, *provider_visual_hints]:"):]
    assert merge.index("is_digital_pocket(") < merge.index("current = provider_by_key.get(key)")


# --- runs cut off by a restart ----------------------------------------------------

def test_cut_off_runs_close_after_two_minutes_and_on_viewing():
    assert recognition.ABANDONED_AFTER_MINUTES == 2
    source = (APP / "recognition.py").read_text(encoding="utf-8")
    listing = source[source.index("async def recognition_runs("):source.index("async def recognition_run(")]
    single = source[source.index("async def recognition_run("):source.index("async def recognition_candidate_image(")]
    assert "await close_abandoned_runs(connection, owner[\"id\"])" in listing
    assert "await close_abandoned_runs(connection, owner[\"id\"])" in single


# --- scanner ------------------------------------------------------------------

def test_scanner_does_not_refetch_a_failed_picture_on_every_redraw():
    js = (APP / "static" / "scanner-flow.js").read_text(encoding="utf-8")
    subprocess.run(["node", "--check", str(APP / "static" / "scanner-flow.js")], check=True)
    assert "const IMAGE_RETRY_AFTER_MS = 120000;" in js
    assert "this.failedImages.set(key, Date.now());" in js
    assert "Date.now() - failedAt < IMAGE_RETRY_AFTER_MS" in js
    assert "this.failedImages.clear();" in js


def test_scanner_feedback_says_where_the_choice_came_from():
    js = (APP / "static" / "scanner-flow.js").read_text(encoding="utf-8")
    assert '"chosen from search" : "chosen from scan suggestions"' in js
    choose = js[js.index("async chooseSearch(row)"):]
    assert "edit.pickedFromSearch = true;" in choose[:600]


def test_stored_order_is_the_engine_order():
    source = (APP / "recognition.py").read_text(encoding="utf-8")
    assert 'combined = sorted(resolved["candidates"], key=candidate_display_order)' in source


# --- replay script -------------------------------------------------------------------

def test_replay_counts_the_kept_card():
    import sys
    sys.path.insert(0, str(SCRIPTS))
    import recognition_replay

    selected = {"id": str(uuid4()), "name": "Bronzong", "set_name": "Pitch Black", "card_number": "064/84",
                "variant": "me05-064", "language": "English", "provider": "TCGdex", "provider_id": "me05-064"}
    run = {"id": str(uuid4()), "obs": pokemon().model_dump(), "outcome": "CORRECTED_BY_SEARCH",
           "label": "OUR_SEARCH", "selected": selected, "cands": [], "items": [
               provider("TCGdex", "me02-064", "Sandile", "064/094", system_code="POKEMON_TCG",
                        set_id="me02", set_name="Phantasmal Flames"),
               provider("TCGdex", "A2a-059", "Bronzong", "059/096", system_code="POKEMON_TCG",
                        set_id="A2a", set_name="Triumphant Light", identity_score=0.9),
               provider("TCGdex", "me05-064", "Bronzong", "064/84", system_code="POKEMON_TCG",
                        set_id="me05", set_name="Pitch Black", identity_score=0.5)]}
    report = recognition_replay.replay([run])
    assert report["by_game"]["Pokemon"]["suggestion_right"] == 1
    assert report["answered"][0]["suggested_id"] == "me05-064"
