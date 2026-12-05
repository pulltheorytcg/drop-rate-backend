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
    other_message = ("This exact slab is already listed for sale on Drop Rate by another seller. One certificate "
                     "can only be listed once. If you bought it from them, it can be added once their listing is "
                     "sold or withdrawn.")
    assert other.detail == hidden.detail == {"code": "SLAB_ALREADY_IN_STOCK", "message": other_message}
    assert "INV-2" not in json.dumps(other.detail)


def test_another_sellers_slab_is_named_by_grader_and_certificate_and_founders_see_the_holder():
    """5 Dec 2026: ACE 590532 was refused for the test account; it is the main store's own slab."""
    other = owner_portal_api.slab_already_in_stock({"owner_id": "b", "inventory_code": "INV-2"}, "a",
                                                   grading_company="ace", certificate_number=" 590532 ")
    assert other.detail["message"].startswith("This exact slab (ACE 590532) is already listed for sale on Drop Rate")
    assert "It is held by" not in other.detail["message"]
    founder = owner_portal_api.slab_already_in_stock({"owner_id": "b"}, "a", grading_company="ACE",
                                                     certificate_number="590532", holder_name="Drop Rate main store")
    assert founder.detail["message"].endswith("It is held by Drop Rate main store.")
    same = owner_portal_api.slab_already_in_stock({"owner_id": "a", "inventory_code": "INV-1"}, "a",
                                                  grading_company="ACE", certificate_number="590532",
                                                  holder_name="ignored")
    assert same.detail["message"] == "This slab is already in Drop Rate stock in this collection (INV-1)."


def test_only_active_stock_blocks_a_certificate():
    sql = owner_portal_api.EXISTING_CERTIFICATE_SQL
    assert "i.status in ('DRAFT', 'INSPECTION', 'APPROVED', 'RESERVED')" in sql
    migration = (ROOT / "database/migrations/20261205180000_slab_certificate_unique_while_active.sql").read_text(
        encoding="utf-8")
    assert "status in ('DRAFT', 'INSPECTION', 'APPROVED', 'RESERVED')" in migration
    assert "create unique index inventory_items_grader_certificate_unique" in migration
    assert "SOLD" not in migration.split("create unique index")[1] and "WITHDRAWN" not in migration.split(
        "create unique index")[1]
    # The raw-card and product paths carry no cross-account block (owner rule, 5 Dec 2026).
    api = (ROOT / "backend/app/owner_portal_api.py").read_text(encoding="utf-8")
    assert api.count("EXISTING_CERTIFICATE_SQL") == 2      # defined once, used only by the graded intake
    unique_on_catalogue = [line for line in (ROOT / "database/migrations").glob("*.sql")
                           if "unique index" in line.read_text(encoding="utf-8").lower()
                           and "inventory_items (catalogue_id" in line.read_text(encoding="utf-8").lower()]
    assert unique_on_catalogue == []
