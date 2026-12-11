"""Fable's recheck rule for suspected picture taps (11 Dec 2026, migration 20261209100000): the rechecks come first;
two agreeing answers are truth; a differing recheck needs a third answer. Each replaced function is the 20261209090000
one with only the trusted-label test in place of the suspect-only test (and the queue order). Postgres behaviour:
tests/recognition_bench_labels_postgres.py."""
from __future__ import annotations

from pathlib import Path

from app import benchmark_exclusions as bx
from app import scan_bench as bench

MIGRATIONS = Path(__file__).resolve().parents[1] / "database" / "migrations"
NEW = (MIGRATIONS / "20261209100000_bench_suspect_recheck_rule.sql").read_text(encoding="utf-8").replace("\r\n", "\n")
OLD = (MIGRATIONS / "20261209090000_bench_suspect_picture_taps.sql").read_text(encoding="utf-8").replace("\r\n", "\n")


def _function(text: str, name: str) -> str:
    start = text.index(f"function tcg.{name}(p_")
    return text[start:text.index("\n$$;\n", start)]


def test_the_queue_is_the_previous_one_with_only_the_trusted_test_and_the_order():
    old, new = _function(OLD, "scan_bench_queue"), _function(NEW, "scan_bench_queue")
    expected = old.replace(
        "and tcg.recognition_bench_label_suspect_reason(l.level, l.picked_from, l.picked_via,\n"
        "                                                                            l.labelled_at) is null)",
        "and tcg.recognition_bench_label_trusted(l.id))").replace(
        "and tcg.recognition_bench_label_suspect_reason(l.level, l.picked_from, l.picked_via,\n"
        "                                                                                l.labelled_at) is not null)",
        "and not tcg.recognition_bench_label_trusted(l.id))").replace(
        "array['UNLABELLED','SUSPECT_TAP_RECHECK','RANK_BUG_8DEC',", "array['SUSPECT_TAP_RECHECK','UNLABELLED','RANK_BUG_8DEC',")
    assert expected != old
    assert new == expected


def test_the_recheck_rows_use_the_trusted_test_only():
    old, new = _function(OLD, "scan_bench_recheck_rows"), _function(NEW, "scan_bench_recheck_rows")
    assert new == old.replace(
        "    -- 11 Dec 2026: a label that may have been a picture tap is not compared\n"
        "    where tcg.recognition_bench_label_suspect_reason(l.level, l.picked_from, l.picked_via,\n"
        "                                                     l.labelled_at) is null;",
        "    -- 11 Dec 2026: a label that may have been a picture tap (or a recheck that differs from one) is not compared\n"
        "    where tcg.recognition_bench_label_trusted(l.id);")


def test_the_rule_is_read_only_and_one_place():
    body = "\n".join(line for line in NEW.splitlines() if not line.strip().startswith("--")).lower()
    for forbidden in ("delete from", "update tcg.", "insert into", "alter table", "drop "):
        assert forbidden not in body, forbidden
    assert body.count("create function tcg.recognition_bench_label_recheck_state(p_label_id uuid)") == 1
    assert body.count("create function tcg.recognition_bench_label_trusted(p_label_id uuid)") == 1
    assert "is distinct from 'differs'" in body and "w.level = 'withdrawn'" in body


def test_every_read_uses_the_trusted_test_and_exclusions_know_a_dispute():
    for sql in (bench.COUNTS_SQL, bench.DISPUTED_SQL, bench.PRINTING_REPORT_SQL):
        assert "tcg.recognition_bench_label_trusted(l.id)" in sql
    disputed = {"level": "PRINTING", "picked_from": "CANDIDATES", "picked_via": "ROW_BUTTON",
                "labelled_at": "2026-12-11 12:00:00+00", "recheck_state": "DIFFERS"}
    assert bx.excluded_reason({"bench_label": disputed}, None) == "SUSPECT_TAP_DISPUTED"
    assert bx.excluded_reason({"bench_label": {**disputed, "recheck_state": "AGREES"}}, None) is None
