"""Event printing labels for library rows (Plan 25, 5 Dec 2026): the override table, the order and the display."""
from __future__ import annotations

import asyncio
from pathlib import Path

from app import recognition_printing_order as order
from app import reference_event_labels as labels
import plan23_resolver_scenarios as scenario

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "database/migrations/20261205170000_reference_card_event_labels.sql"


def library(provider_id, score=0.98):
    return {"source_kind": "PROVIDER", "hard_rejected": False, "provider_id": provider_id, "score": score,
            "candidate_snapshot": {"name": "Kid & Killer", "base_card_id": "EB01-003"}}


def catalogue(variant, score=1.0, name="Kid & Killer"):
    return {"source_kind": "CATALOGUE", "hard_rejected": False, "provider_id": "catalogue:x", "score": score,
            "candidate_snapshot": {"name": name, "card_number": "EB01-003", "variant": variant,
                                   "set_name": "Promotion card"}}


def test_the_table_is_new_guarded_and_holds_no_rows():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert sql.split("\n\n")[-1].strip().endswith("commit;") and "\nbegin;\n" in sql
    assert "enable row level security" in sql and "tcg.is_platform_admin()" in sql
    assert "insert into" not in sql.lower() and "Rollback: drop table tcg.reference_card_event_labels" in sql
    assert "'PARTICIPATION','FINALIST','CHAMPION','TOP','JUDGE','WINNER'" in sql


def test_candidates_get_the_label_of_their_printing_id():
    finalist, generic = library("EB01-003_p3"), catalogue("EB01-003_p2")
    assert labels.printing_ids(finalist) == ["EB01-003_p3"] and labels.printing_ids(generic) == ["EB01-003_p2"]
    assert labels.printing_ids(library("EB01-003")) == []                          # the base printing has no event
    out = labels.with_labels([finalist, generic], {"EB01-003_p3": ("FINALIST", "Regionals Finalist"),
                                                   "EB01-003_p2": ("PARTICIPATION", "Regionals")})
    assert out[0]["candidate_snapshot"]["event_role"] == "FINALIST"
    assert out[1]["candidate_snapshot"]["event_label"] == "Regionals"
    assert "event_role" not in finalist["candidate_snapshot"]                     # inputs are not changed


def test_a_failed_read_changes_nothing():
    class Broken:
        async def fetch(self, *_args):
            raise RuntimeError("down")
    candidates = [library("EB01-003_p3")]
    assert asyncio.run(labels.attach_event_labels(Broken(), candidates)) is candidates


def test_a_finalist_label_puts_that_printing_after_the_plain_event_card():
    read = scenario.observation(art_treatment_text="Full-card artwork with REGIONALS event logo",
                                visible_markers=["REGIONALS"], finish_text="", name_guess="Kid & Killer",
                                card_number="EB01-003", ocr_lines=["REGIONALS", "EB01-003"])
    finalist = labels.with_labels([library("EB01-003_p3", 0.99)], {"EB01-003_p3": ("FINALIST", "Regionals Finalist")})[0]
    plain = labels.with_labels([library("EB01-003_p2", 0.97)], {"EB01-003_p2": ("PARTICIPATION", "Regionals")})[0]
    ordered, _ = order.order_by_description(read, [finalist, plain])
    assert ordered[0] is plain and ordered[1] is finalist


def test_the_scan_reads_labels_and_the_scanner_shows_them():
    recognition = (ROOT / "backend/app/recognition.py").read_text(encoding="utf-8")
    assert recognition.index("attach_event_labels(connection, combined)") < recognition.index(
        "combined, printing_flags = order_by_description(observation, combined)")
    js = (ROOT / "backend/app/static/scanner-flow.js").read_text(encoding="utf-8")
    assert "card.event_label," in js


def test_a_participation_label_alone_never_puts_a_row_ahead_of_an_unknown_sibling():
    # Pass 2, 5 Dec 2026: FINALIST card EB01-003_p3 was read as participation (the winner word was
    # missed). A participation label is "stamp seen, no winner word read", so it does not outrank
    # a sibling nobody has labelled, whatever the reader saw.
    stamp_only = scenario.observation(art_treatment_text="REGIONALS event logo", visible_markers=["REGIONALS"],
                                      finish_text="", name_guess="Kid & Killer", card_number="EB01-003",
                                      ocr_lines=["REGIONALS", "EB01-003"])
    winner_read = scenario.observation(art_treatment_text="REGIONALS event logo, FINALIST", finish_text="",
                                       visible_markers=["REGIONALS", "FINALIST"], name_guess="Kid & Killer",
                                       card_number="EB01-003", ocr_lines=["REGIONALS", "FINALIST", "EB01-003"])
    unknown = library("EB01-003_p3", 0.99)
    labelled = labels.with_labels([library("EB01-003_p2", 0.97)], {"EB01-003_p2": ("PARTICIPATION", "Regionals")})[0]
    for read in (stamp_only, winner_read):
        ordered, flags = order.order_by_description(read, [unknown, labelled])
        assert ordered == [unknown, labelled] and order.PRINTING_FROM_DESCRIPTION not in flags
    assert order.event_role(labelled) is None


def test_a_participation_label_still_sorts_against_a_known_winner_row():
    stamp_only = scenario.observation(art_treatment_text="REGIONALS event logo", visible_markers=["REGIONALS"],
                                      finish_text="", name_guess="Kid & Killer", card_number="EB01-003",
                                      ocr_lines=["REGIONALS", "EB01-003"])
    winner = labels.with_labels([library("EB01-003_p4", 0.99)], {"EB01-003_p4": ("CHAMPION", "Event Champion")})[0]
    plain = labels.with_labels([library("EB01-003_p2", 0.97)], {"EB01-003_p2": ("PARTICIPATION", "Regionals")})[0]
    unknown = library("EB01-003_p3", 0.96)
    ordered, _ = order.order_by_description(stamp_only, [winner, plain, unknown])
    assert ordered == [plain, unknown, winner]              # the winner row moves; plain and unknown keep their order
