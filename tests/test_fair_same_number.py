"""Fair same-number order (8 Dec 2026, Fable's rule; TCG_RECOGNITION_FAIR_SAME_NUMBER, off by default)."""
from __future__ import annotations

import dataclasses
from pathlib import Path

from app.recognition_engine import fair_beats, fair_same_number_order
from app.settings import Settings

ROOT = Path(__file__).resolve().parents[1]


def library(i, number="OP06-119", language="Japanese", visual=None, **extra):
    signals = {"card_number": {"match": 1.0, "candidate": number}, "language": {"match": 1.0},
               "visual": {"match": visual or 0.0, "available": visual is not None}}
    return {"candidate_key": f"p{i}", "source_kind": "PROVIDER", "provider_language": language, "score": 0.822,
            "signals": signals, "candidate_snapshot": {"base_card_id": number, "language": language, "name": "サンジ"}, **extra}


def catalogue(i, number="OP06-119", language="Japanese", visual=None, name_match=0.0, **extra):
    signals = {"card_number": {"match": 1.0, "candidate": number}, "language": {"match": 1.0},
               "name": {"match": name_match, "confidence": 0.97, "candidate": "Sanji"},
               "rarity": {"match": 0.0, "confidence": 0.4, "candidate_values": ["SR"]},
               "visual": {"match": visual or 0.0, "available": visual is not None, "provisional_match": 0.0}}
    return {"candidate_key": f"c{i}", "source_kind": "CATALOGUE", "score": 0.731, "signals": signals,
            "candidate_snapshot": {"card_number": number, "language": language, "name": "Sanji"}, **extra}


def keys(rows):
    return [row["candidate_key"] for row in rows]


def test_the_op06_119_case_puts_the_catalogue_row_first():
    rows = [library(1), library(2), library(3), library(4), catalogue(5), library(6, score=0.633)]
    assert keys(fair_same_number_order(rows)) == ["c5", "p1", "p2", "p3", "p4", "p6"]
    assert keys(rows) == ["p1", "p2", "p3", "p4", "c5", "p6"]          # the input is not changed


def test_missing_evidence_is_neutral_and_shared_evidence_decides():
    assert not fair_beats(library(1), catalogue(2))                     # nothing shared beyond number/language
    assert fair_beats(library(1, visual=0.9), catalogue(2, visual=0.5))  # both carry a picture: the better one
    assert not fair_beats(library(1, visual=0.505), catalogue(2, visual=0.5))   # within the margin: a tie
    rows = [library(1, visual=0.9), catalogue(2, visual=0.5)]
    assert keys(fair_same_number_order(rows)) == ["p1", "c2"]


def test_only_rows_of_the_same_number_and_language_are_compared():
    other_number = [library(1, number="OP06-118"), catalogue(2)]
    other_language = [library(1, language="English"), catalogue(2)]
    assert keys(fair_same_number_order(other_number)) == ["p1", "c2"]
    assert keys(fair_same_number_order(other_language)) == ["p1", "c2"]


def test_a_catalogue_row_stops_below_a_library_row_that_beats_it():
    rows = [library(1), library(2, visual=0.9), library(3), catalogue(4, visual=0.4)]
    assert keys(fair_same_number_order(rows)) == ["p1", "p2", "c4", "p3"]


def test_flagged_and_rejected_rows_never_move_and_catalogue_order_is_kept():
    rows = [library(1), catalogue(2, hard_rejected=True), catalogue(3, language_conflict=True), catalogue(4), catalogue(5)]
    assert keys(fair_same_number_order(rows)) == ["c4", "c5", "p1", "c2", "c3"]
    rows = [library(1, number_name_conflict=True), catalogue(2)]
    assert keys(fair_same_number_order(rows)) == ["p1", "c2"]


def test_off_by_default_and_only_applied_under_its_setting():
    defaults = {f.name: f.default for f in dataclasses.fields(Settings)}
    assert defaults["recognition_fair_same_number"] is False
    source = (ROOT / "backend/app/recognition.py").read_text(encoding="utf-8")
    assert 'if getattr(settings, "recognition_fair_same_number", False):\n' in source
    assert "        combined = fair_same_number_order(combined)\n" in source


def test_same_printing_only_moves_past_its_own_printing_and_stops_at_another():
    from app.recognition_engine import same_printing
    own = library(1, provider="Punk Records", provider_id="OP06-119_p1")
    other = library(2, provider="Punk Records", provider_id="OP06-119_p2")
    row = catalogue(3)
    row["signals"]["provider"] = {"provider": "Punk Records", "provider_id": "OP06-119_p1"}
    row["signals"]["provider_print"] = {"match": 1.0}
    assert same_printing(own, row) and not same_printing(other, row)
    assert keys(fair_same_number_order([other, own, row], same_printing_only=True)) == ["p2", "c3", "p1"]
    assert keys(fair_same_number_order([own, other, row], same_printing_only=True)) == ["p1", "p2", "c3"]
    by_set = library(4)
    by_set["candidate_snapshot"].update(set_name="PRB-02 Best Vol. 2", variant="Foil")
    plain = catalogue(5)
    plain["candidate_snapshot"].update(set_name="PRB 02 best vol 2", variant="foil")
    assert same_printing(by_set, plain)
    assert keys(fair_same_number_order([by_set, plain], same_printing_only=True)) == ["c5", "p4"]
