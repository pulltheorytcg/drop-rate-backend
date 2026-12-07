"""Test-account phone test, 6 Dec 2026 (21:17): version order, clear numbers, the free reader.

- Only an explicit marker puts a special printing first (see test_printing_order_by_reader).
- A number read clearly (>= 0.95) shows its printings before same-name cards with other numbers
  (Mega Manectric ex 032/063 read at 0.97; 077/63 came first).
- The free reader no longer calls one number in two library forms ("019/64", "19/64") a tie.
- The shadow record keeps the strip text, to see why Dragon Ball Super Masters numbers are not read.
"""
from __future__ import annotations

import plan23_resolver_scenarios as scenario
from app import free_number_reader as reader
from app import recognition_engine as engine


def row(number, score, name="Mega Manectric ex", rejected=False):
    return {"candidate_key": number, "score": score, "printing_score": 0.0, "hard_rejected": rejected,
            "rejection_reasons": ["x"] if rejected else [], "candidate_snapshot": {"name": name, "card_number": number}}


def manectric(confidence):
    return scenario.observation(game="Pokemon", language="Japanese", name_guess="メガライボルトex",
                                name_english_guess="Mega Manectric ex", card_number="032/063",
                                card_number_confidence=confidence)


def test_a_clearly_read_number_comes_before_other_numbers_of_the_same_name():
    ranked = [row("077/63", 0.99), row("032/063", 0.97)]
    out = engine.prefer_read_number(manectric(0.97), [dict(r) for r in ranked])
    shown = sorted(out, key=engine.candidate_display_order)
    assert shown[0]["candidate_snapshot"]["card_number"] == "032/063"
    # 7 Dec 2026: from 0.30 an exact number on a row with the clearly read name counts (Kaido P-040).
    unsure = engine.prefer_read_number(manectric(0.20), [dict(r) for r in ranked])
    assert sorted(unsure, key=engine.candidate_display_order)[0]["candidate_snapshot"]["card_number"] == "077/63"


def test_nothing_is_marked_when_the_read_number_already_comes_first():
    ranked = [row("032/063", 0.99), row("077/63", 0.97)]
    out = engine.prefer_read_number(manectric(0.97), [dict(r) for r in ranked])
    assert all("read_number_match" not in item for item in out)        # stored results stay as they were


def test_one_number_in_two_library_forms_is_not_a_tie():
    assert reader.snap_number(["019/064"], ["019/64", "19/64"]) == ("019/64", 0)
    assert reader.snap_number(["19/64"], ["019/64", "19/64"]) == ("19/64", 0)       # the form as read
    assert reader.snap_number(["OP01-001"], ["OP01-002", "OP01-003"])[0] is None     # a real tie stays one


def test_the_shadow_record_keeps_the_strip_text():
    record = reader.shadow_record(strip_text="BT18-O43 SR", name_text="", prefixes={"BT18": [3]},
                                  candidates={}, paid_number="BT18-043", ms_ocr=1.0, ms_total=2.0)
    assert record["strip_text"] == "BT18-O43 SR"
    long = reader.shadow_record(strip_text="x" * 500, name_text="", prefixes={}, candidates={},
                                paid_number=None, ms_ocr=None, ms_total=1.0)
    assert len(long["strip_text"]) == 120
