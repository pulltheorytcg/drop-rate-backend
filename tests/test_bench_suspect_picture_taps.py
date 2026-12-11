"""Scan bench labels that may have been picture taps (11 Dec 2026, Fable's rule after #1534): one rule, kept but never
truth, back in the founder's queue as blind rechecks; and every label records the control that made it.
The Postgres behaviour is in tests/recognition_bench_labels_postgres.py."""
from __future__ import annotations

import re
from pathlib import Path

from app import benchmark_exclusions as bx
from app import scan_bench as bench

ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS = ROOT / "database" / "migrations"
NEW = (MIGRATIONS / "20261209090000_bench_suspect_picture_taps.sql").read_text(encoding="utf-8").replace("\r\n", "\n")
RULE = "tcg.recognition_bench_label_suspect_reason("


def _function(text: str, name: str) -> str:
    start = text.index(f"function tcg.{name}(p_")   # the definition, not a rollback comment
    return text[start:text.index("\n$$;\n", start)]


def _strip_queue(body: str) -> str:
    """The new queue body with the added rule lines taken back out."""
    lines = body.split("\n")
    out, skip = [], 0
    for line in lines:
        if skip:
            skip -= 1
            continue
        if "11 Dec 2026: a label that may have been a picture tap does not take the scan out" in line:
            skip = 2   # the comment, the condition and its continuation
            continue
        if "11 Dec 2026: this founder's own label may have been a picture tap" in line:
            skip = 5   # the comment and the whole new "when ... then 'SUSPECT_TAP_RECHECK'" branch
            continue
        out.append(line)
    text = "\n".join(out)
    text = text.replace("where l.run_id = s.run_id and l.labelled_by = tcg.current_user_id()\n",
                        "where l.run_id = s.run_id and l.labelled_by = tcg.current_user_id())\n")
    return text.replace("array['UNLABELLED','SUSPECT_TAP_RECHECK','RANK_BUG_8DEC','PRINTING_UNKNOWN',\n"
                        "                                  'FOUNDER_ADDED','CARDSIGHT_ASSISTED','SELLER_RECHECK']",
                        "array['UNLABELLED','RANK_BUG_8DEC','PRINTING_UNKNOWN','FOUNDER_ADDED',\n"
                        "                                  'CARDSIGHT_ASSISTED','SELLER_RECHECK']")


def test_the_queue_is_the_current_one_plus_only_the_suspect_recheck():
    old = _function((MIGRATIONS / "20261209060000_bench_skip_test_uploads.sql").read_text(encoding="utf-8")
                    .replace("\r\n", "\n"), "scan_bench_queue")
    new = _function(NEW, "scan_bench_queue")
    assert new.count(RULE) == 2 and "'SUSPECT_TAP_RECHECK'" in new
    assert _strip_queue(new) == old


def test_the_recheck_rows_are_the_current_ones_plus_only_the_filter():
    old = _function((MIGRATIONS / "20261209040000_scan_bench_admin_reads.sql").read_text(encoding="utf-8")
                    .replace("\r\n", "\n"), "scan_bench_recheck_rows")
    new = _function(NEW, "scan_bench_recheck_rows")
    added = ("\n    -- 11 Dec 2026: a label that may have been a picture tap is not compared\n"
             "    where tcg.recognition_bench_label_suspect_reason(l.level, l.picked_from, l.picked_via,\n"
             "                                                     l.labelled_at) is null;")
    assert added in new
    assert new.replace(added, ";") == old


def test_nothing_is_deleted_or_rewritten_and_the_rule_is_one_place():
    body = "\n".join(line for line in NEW.splitlines() if not line.strip().startswith("--")).lower()
    assert "delete from" not in body and "update tcg." not in body and "insert into tcg.recognition_bench" not in body
    assert not re.search(r"\bdrop\s+(table|function|view|column)\b", body)
    assert body.count("create function tcg.recognition_bench_label_suspect_reason(") == 1
    assert "immutable" in body
    assert "'suspect_picture_tap'" in body and "p_picked_via is null" in body
    assert "p_level = 'printing' and p_picked_from = 'candidates'" in body


def test_counts_disputes_and_the_report_leave_suspects_out():
    for sql in (bench.COUNTS_SQL, bench.DISPUTED_SQL, bench.PRINTING_REPORT_SQL):
        assert "tcg.recognition_bench_label_trusted(l.id)" in sql   # 20261209100000: suspect or disputed


def test_every_label_names_its_control():
    assert "picked_via" in bench.INSERT_VIA_SQL and "$14" in bench.INSERT_VIA_SQL
    controls = set(bench.BenchLabel.model_fields["picked_via"].annotation.__args__[0].__args__)
    in_sql = set(re.findall(r"'([A-Z_]+)'", NEW.split("add column picked_via", 1)[1].split(";", 1)[0]))
    # 11 Dec 2026: the latest picked_via check (migration 20261209180000) adds VERSION_NOT_LISTED_BUTTON.
    latest = (MIGRATIONS / "20261209180000_bench_version_not_listed.sql").read_text(encoding="utf-8")
    in_latest = set(re.findall(r"'([A-Z_]+)'", latest.split("add constraint recognition_bench_labels_picked_via_check", 1)[1]
                               .split(";", 1)[0]))
    assert in_sql <= in_latest and in_latest - in_sql == {"VERSION_NOT_LISTED_BUTTON"}
    assert controls == in_latest
    js = (ROOT / "backend" / "app" / "static" / "founder-scan-bench.js").read_text(encoding="utf-8")
    calls = re.findall(r"answer\(\{[^}]*\}\)", js)
    assert calls and all("picked_via" in c for c in calls), [c for c in calls if "picked_via" not in c]
    for control in controls:
        assert f'"{control}"' in js, control


def test_a_new_label_replaces_the_founders_current_one():
    text = (ROOT / "backend" / "app" / "scan_bench.py").read_text(encoding="utf-8")
    assert "mine = await connection.fetchrow(MY_CURRENT_SQL, payload.run_id)" in text
    assert bx.SUSPECT_TAP_WINDOW[0] == "2026-12-08T22:47:18"
