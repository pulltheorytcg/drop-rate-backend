"""Pane checks tagged by the scanner never reach the scan bench (9 Dec 2026): the two benchmark reads skip runs whose
capture_quality.test_upload is true, and change nothing else (each body is the previous one plus that condition)."""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "database" / "migrations"
NEW = (ROOT / "20261209060000_bench_skip_test_uploads.sql").read_text(encoding="utf-8").replace("\r\n", "\n")
TAG = "coalesce(r.provider_evidence->'capture_quality'->>'test_upload', 'false') <> 'true'"


def _function(text: str, name: str) -> str:
    start = text.index(f"function tcg.{name}(p_")   # the definition, not a rollback comment
    return text[start:text.index("\n$$;\n", start)]


def _without_tag(body: str) -> str:
    lines = [line for line in body.split("\n") if TAG not in line and "9 Dec 2026: a pane check's upload" not in line]
    return "\n".join(lines)


def test_each_read_is_the_previous_body_plus_only_the_tag_condition():
    for name, previous in (("benchmark_kept_answers", "20261207030000_benchmark_kept_answers.sql"),
                           ("scan_bench_queue", "20261209040000_scan_bench_admin_reads.sql")):
        old = _function((ROOT / previous).read_text(encoding="utf-8").replace("\r\n", "\n"), name)
        new = _function(NEW, name)
        assert TAG in new, name
        assert _without_tag(new) == old, f"{name}: only the tag condition may change"


def test_same_signatures_replaced_in_place_no_new_grants():
    assert NEW.count("create or replace function tcg.benchmark_kept_answers(p_owner_ids uuid[])") == 1
    assert NEW.count("create or replace function tcg.scan_bench_queue(p_owner_ids uuid[], p_skip uuid[], p_limit integer)") == 1
    assert "grant " not in NEW.lower() and "drop " not in NEW.lower().split("-- rollback")[0].replace("-- ", "")
    assert NEW.count("security definer") == 2 and NEW.count("set search_path to 'pg_catalog'") == 2
