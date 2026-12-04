"""Video review 4 Dec 2026, item A: a failed scan was a dead end.

When recognition failed (from 11:42:28 UTC the AI service refused every call),
the sheet pointed the seller to search, but the scanner refused to search
("Retry the scan first so the correction has completed recognition
evidence.") and the seller intake refused FAILED runs. A card found by search
can now be added; the answer is a search correction marked
RECOGNITION_INCOMPLETE, never picture training and never test-set truth.
"""
from pathlib import Path

from app.recognition_scoreboard import freeze_sql

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "backend/app"


def test_the_seller_intake_takes_a_failed_scan_only_with_a_search_correction():
    source = (APP / "owner_portal_api.py").read_text(encoding="utf8")
    assert 'if run["status"] not in {"EXACT_CANDIDATE", "NEEDS_REVIEW", "NO_MATCH", "FAILED"}:' in source
    assert 'if run["status"] == "FAILED" and feedback["outcome"] != "CORRECTED_BY_SEARCH":' in source


def test_the_feedback_route_already_takes_a_search_correction_on_a_failed_scan_and_never_learns_from_it():
    source = (APP / "recognition.py").read_text(encoding="utf8")
    assert 'if payload.outcome == "CORRECTED_BY_SEARCH":\n                feedback_statuses.add("FAILED")' in source
    block = source[source.index('elif run["status"] == "FAILED":'):]
    assert '"reason": "RECOGNITION_INCOMPLETE"' in block[:400]
    assert source.index('elif run["status"] == "FAILED":') < source.index("learning_example = await materialize_learning_example(")


def test_a_failed_scan_is_never_frozen_into_the_test_set():
    for ready in (True, False):
        assert "and r.status<>'FAILED'" in freeze_sql(ready)


def test_the_scanner_searches_and_adds_after_a_failed_scan():
    js = (APP / "static/scanner-flow.js").read_text(encoding="utf8")
    assert "Retry the scan first so the correction has completed recognition evidence." not in js
    assert '"RECOGNITION_INCOMPLETE · chosen from search"' in js
    assert "(!graded(edit) && !correctable(edit.item))" in js
    assert "(usableRun(edit.item) || searchPickOnFailed(edit.item, edit.searchSelected))" in js
