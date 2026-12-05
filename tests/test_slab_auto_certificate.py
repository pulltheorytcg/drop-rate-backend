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


def test_the_server_refuses_only_the_same_sellers_own_slab():
    same = owner_portal_api.slab_already_in_stock({"owner_id": "a", "inventory_code": "INV-1"}, "a")
    unknown = owner_portal_api.slab_already_in_stock(None, "a")
    assert same.status_code == unknown.status_code == 409
    assert same.detail == {"code": "SLAB_ALREADY_IN_STOCK",
                           "message": "This slab is already in Drop Rate stock in this collection (INV-1)."}
    assert unknown.detail["message"] == "This slab is already in Drop Rate stock in this collection."


def api_text():
    return (ROOT / "backend/app/owner_portal_api.py").read_text(encoding="utf-8")


def test_only_the_sellers_own_active_stock_blocks_a_certificate():
    """Owner decision, 5 Dec 2026: duplicates are allowed across accounts; a sold or withdrawn slab never blocks."""
    sql = owner_portal_api.EXISTING_CERTIFICATE_SQL
    assert "and i.owner_id = $3" in sql and "i.status in ('DRAFT', 'INSPECTION', 'APPROVED', 'RESERVED')" in sql
    migration = (ROOT / "database/migrations/20261205180000_slab_certificate_unique_per_seller.sql").read_text(
        encoding="utf-8")
    index = migration.split("create unique index")[1]
    assert "owner_id," in index and "status in ('DRAFT', 'INSPECTION', 'APPROVED', 'RESERVED')" in index
    assert index.lstrip().startswith("inventory_items_grader_certificate_per_owner_unique")
    assert "drop index if exists tcg.inventory_items_grader_certificate_unique;" in migration
    assert '"inventory_items_grader_certificate_per_owner_unique"' in api_text()
    assert "\nbegin;\n" in migration and migration.rstrip().endswith("commit;")
    api = (ROOT / "backend/app/owner_portal_api.py").read_text(encoding="utf-8")
    assert "another seller" not in api and "under another account" not in api
    assert "check_cross_account_certificate" in api
    # Raw cards and products: no unique index on catalogue_id anywhere (two owners may add the same card).
    for path in (ROOT / "database/migrations").glob("*.sql"):
        text = path.read_text(encoding="utf-8").lower()
        assert not ("unique index" in text and "inventory_items (catalogue_id" in text), path.name


def test_a_slab_in_another_account_is_flagged_and_alerted_not_refused(monkeypatch):
    import asyncio
    from contextlib import asynccontextmanager
    from uuid import uuid4
    from app import slab_certificate_alerts as alerts

    executed, raised = [], []

    class Connection:
        async def fetch(self, sql, *args):
            assert "i.owner_id <> $2" in sql
            return [{"inventory_code": "INV-MAIN"}]

        async def execute(self, sql, *args):
            executed.append((sql, args))

    @asynccontextmanager
    async def connection(*_args, **_kwargs):
        yield Connection()

    async def fake_alert(pool, code, reference, *, metadata=None):
        raised.append((code, reference, metadata))
        return True

    monkeypatch.setattr(alerts, "_actor", lambda: uuid4())
    monkeypatch.setattr(alerts, "user_connection", connection)
    monkeypatch.setattr(alerts, "raise_channel_alert", fake_alert)
    flagged = asyncio.run(alerts.check_cross_account_certificate(
        object(), inventory_id=uuid4(), owner_id=uuid4(), inventory_code="INV-NEW", grading_company="ACE",
        certificate_number="590532", label="ACE 590532"))
    assert flagged and "CERTIFICATE_ALSO_IN_OTHER_ACCOUNT" in executed[0][1][1]
    assert raised == [("CERTIFICATE_ALSO_IN_OTHER_ACCOUNT", "ACE 590532: INV-NEW also in INV-MAIN",
                       {"new_inventory_code": "INV-NEW", "other_inventory_codes": ["INV-MAIN"]})]
    from app import channel_alerts
    assert "CERTIFICATE_ALSO_IN_OTHER_ACCOUNT" in channel_alerts._ALERTS


def test_a_failed_check_never_affects_the_add(monkeypatch):
    import asyncio
    from uuid import uuid4
    from app import slab_certificate_alerts as alerts
    monkeypatch.setattr(alerts, "_actor", lambda: None)
    assert asyncio.run(alerts.check_cross_account_certificate(
        object(), inventory_id=uuid4(), owner_id=uuid4(), inventory_code="INV", grading_company="PSA",
        certificate_number="1", label="PSA 1")) is False
