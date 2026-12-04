"""Slabs scanned in Auto mode (scan test 4 Dec 2026).

The reader saw "Certification number 113437109" and "GEM MT 10" on a PSA label,
but the scanner dropped both and never looked the certificate up; a slab already
in stock was then refused twelve times with a bare 409. These checks pin the
fix: label fields in the reader's answer, a wider free-text fallback, one
automatic look-up (barcode read once from the same photo), and a final,
plain answer when the slab is already in stock.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from app import owner_portal_api
from app.recognition_vision import OBSERVATION_SCHEMA, VISION_INSTRUCTIONS, RecognitionObservation

ROOT = Path(__file__).resolve().parents[1]
FLOW = (ROOT / "backend" / "app" / "static" / "scanner-flow.js").read_text(encoding="utf-8")


def _section(start: str, end: str) -> str:
    return FLOW[FLOW.index(start):FLOW.index(end, FLOW.index(start))]


def test_the_reader_answers_the_label_fields_and_an_older_answer_still_parses():
    for field in ("grader", "certificate_number", "certificate_number_confidence", "grade"):
        assert field in OBSERVATION_SCHEMA["properties"] and field in OBSERVATION_SCHEMA["required"]
    assert "ACE" in OBSERVATION_SCHEMA["properties"]["grader"]["enum"]
    assert "certificate_number is the label's certificate" in VISION_INSTRUCTIONS
    parsed = RecognitionObservation.model_validate({
        "game": "Pokemon", "game_confidence": 0.9, "language": "Japanese", "language_confidence": 0.9,
        "name_guess": "x", "name_confidence": 0.9, "set_name_guess": "", "set_name_confidence": 0,
        "card_number": "078/066", "card_number_confidence": 0.8, "cost": None, "cost_confidence": 0,
        "power": None, "power_confidence": 0, "colors": [], "colors_confidence": 0, "attributes": [],
        "attributes_confidence": 0, "traits": [], "traits_confidence": 0, "effect_text": "", "effect_confidence": 0,
        "rarity_text": "", "rarity_confidence": 0, "card_type_text": "", "card_type_confidence": 0,
        "art_treatment_text": "", "art_treatment_confidence": 0, "finish_text": "", "finish_confidence": 0,
        "visible_markers": [], "ocr_lines": [], "image_quality": "GOOD", "counterfeit_concerns": [], "notes": [],
        "certificate_number": " 1134 37109 "})
    assert (parsed.grader, parsed.certificate_number, parsed.grade) == ("Unknown", "113437109", "")


HINTS = _section("const SLAB_GRADE_WORDS", "const gradeOptions")
GRADERS = FLOW[FLOW.index("const graders = "):FLOW.index(";", FLOW.index("const graders = ")) + 1]


def _hints(observation: dict) -> dict:
    script = f"{GRADERS}\n{HINTS}\nprocess.stdout.write(JSON.stringify(slabLabelHints({json.dumps(observation)})));"
    return json.loads(subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True).stdout)


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_tonights_psa_label_text_now_gives_the_certificate_and_grade():
    # The Eevee slab's own reading (run 6d7124a8), before the label fields existed.
    observed = {"visible_markers": ["PSA grading label", "GEM MT 10", "Certification number 113437109", "HP 50"],
                "ocr_lines": ["2024 POKEMON SV5a JP", "EEVEE", "GEM MT", "10", "113437109", "078/066 AR"]}
    assert _hints(observed) == {"company": "PSA", "certificate": "113437109", "grade": "10"}


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_the_readers_label_fields_come_first_and_character_names_are_not_graders():
    assert _hints({"grader": "ACE", "certificate_number": "590 532", "certificate_number_confidence": 0.9,
                   "grade": "GEM MINT 10", "visible_markers": ["Grading label: 9"]}) == \
        {"company": "ACE", "certificate": "590532", "grade": "10"}
    # Low confidence label digits are not used; "Portgas D. Ace artwork" is not an ACE label.
    assert _hints({"grader": "Unknown", "certificate_number": "590532", "certificate_number_confidence": 0.2,
                   "grade": "", "visible_markers": ["Portgas D. Ace character artwork", "Grading label: 10"]}) == \
        {"company": "", "certificate": "", "grade": "10"}


def test_auto_mode_reads_the_code_once_from_the_same_photo_and_looks_the_certificate_up():
    routed = _section('if (item.mode === "GRADED" && detectedObject === "GRADED_CARD") {', "this.status(item.selected")
    assert "this.autoSlabCertificate(item, photo, epoch)" in routed
    auto = _section("async autoSlabCertificate(item, photo, epoch)", "manualSlab(parsed = {})")
    assert "this.readSlabCodeFromPhoto(photo)" in auto
    assert auto.index("/grading-certificates/qr/resolve") < auto.index("/grading-certificates/lookup")
    assert "verified:" in auto and "official ${data.provider} page" in auto
    reader = _section("async readSlabCodeFromPhoto(photo)", "async autoSlabCertificate")
    assert "this.slabCodeDetector()" in reader and "detector.detect(image)" in reader
    # The pure-JS reader loads through the same lazy helper in both paths (still referenced once).
    assert FLOW.count("DropRateSlabBarcode") == 1
    assert "this.slabCodeDetector()" in _section("async captureSlabQr()", "async slabCodeDetector()")


def test_a_slab_already_in_stock_is_a_final_answer_on_the_phone():
    refused = _section("function refusedSave(error)", "class Scanner")
    assert 'error?.detail?.code === "SLAB_ALREADY_IN_STOCK"' in refused


def test_the_server_names_whose_stock_only_for_the_same_owner():
    same = owner_portal_api.slab_already_in_stock({"owner_id": "a", "inventory_code": "INV-1"}, "a")
    other = owner_portal_api.slab_already_in_stock({"owner_id": "b", "inventory_code": "INV-2"}, "a")
    hidden = owner_portal_api.slab_already_in_stock(None, "a")
    assert same.status_code == other.status_code == hidden.status_code == 409
    assert same.detail == {"code": "SLAB_ALREADY_IN_STOCK",
                           "message": "This slab is already in Drop Rate stock in this collection (INV-1)."}
    assert other.detail == hidden.detail == {"code": "SLAB_ALREADY_IN_STOCK",
                                             "message": "This slab is already in Drop Rate stock under another account."}
    assert "INV-2" not in json.dumps(other.detail)
