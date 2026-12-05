"""The migration gate rehearses pending migrations in one rolled-back transaction (5 Dec 2026)."""
from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("rehearse", ROOT / "scripts/rehearse_pending_migrations.py")
rehearse = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rehearse)
GATE = (ROOT / ".github/workflows/supabase-migrations.yml").read_text(encoding="utf-8")


def test_only_unapplied_files_are_rehearsed_in_order_without_their_own_transaction(tmp_path):
    for name in ("20261205190000_fill.sql", "20261205170000_table.sql", "20261205180000_index.sql", "notes.txt"):
        (tmp_path / name).write_text("select 1;\n")
    assert [p.name for p in rehearse.pending_files(tmp_path, {"20261205170000"})] == [
        "20261205180000_index.sql", "20261205190000_fill.sql"]
    (tmp_path / "x.sql").write_text("-- note\nbegin;\nlock table t in share mode;\ninsert into t values (1);\ncommit;\n")
    assert rehearse.rehearsal_plan(tmp_path / "x.sql") == [(2, "lock table t in share mode"),
                                                          (3, "insert into t values (1)")]


def test_statements_that_cannot_run_in_a_transaction_are_refused():
    for statement in ("create index concurrently i on t (a)", "CREATE UNIQUE INDEX CONCURRENTLY i on t (a)",
                      "drop index concurrently i", "vacuum t", "alter system set x = 1",
                      "-- why\nrefresh materialized view concurrently m", "reindex index concurrently i"):
        assert rehearse.refuses_transaction(statement), statement
    for statement in ("create index i on t (a)", "insert into t select 'vacuum'", "alter table t add column c int"):
        assert not rehearse.refuses_transaction(statement), statement


def test_errors_are_logged_without_row_data():
    class CheckViolation(Exception):
        sqlstate = "23514"
        constraint_name = "reference_card_event_labels_source_check"
        table_name = "reference_card_event_labels"
        message = 'new row for relation "reference_card_event_labels" violates check constraint'
        detail = "Failing row contains (Punk Records, SECRET)."
    line = rehearse.error_line(CheckViolation())
    assert "23514" in line and "reference_card_event_labels_source_check" in line and "SECRET" not in line


def test_apply_refuses_when_the_rehearsal_fails_or_is_skipped(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("SUPABASE_POOLER_URL", "postgresql://example")
    for outcome, mode, code in (("OK", "apply", 0), ("FAILED", "dry-run", 1), ("FAILED", "apply", 1),
                                ("SKIPPED", "dry-run", 0), ("SKIPPED", "apply", 2)):
        async def fake(url, folder, outcome=outcome):
            return outcome, "summary"
        monkeypatch.setattr(rehearse, "rehearse", fake)
        assert rehearse.main([str(tmp_path), "--mode", mode]) == code, (outcome, mode)
    assert "Apply refused" in capsys.readouterr().out
    monkeypatch.delenv("SUPABASE_POOLER_URL")
    assert rehearse.main([str(tmp_path), "--mode", "dry-run"]) == 3


def test_the_limits_and_the_running_job_check_are_the_agreed_ones():
    assert (rehearse.LOCK_TIMEOUT, rehearse.STATEMENT_TIMEOUT, rehearse.TOTAL_LIMIT_S) == ("5s", "60s", 180)
    assert "status = 'RUNNING'" in rehearse.RUNNING_JOBS_SQL and "tcg.catalogue_job_runs" in rehearse.RUNNING_JOBS_SQL
    source = (ROOT / "scripts/rehearse_pending_migrations.py").read_text(encoding="utf-8")
    assert "await transaction.rollback()" in source and ".commit()" not in source


def test_the_gate_rehearses_before_preview_and_apply_in_both_modes():
    step = GATE.index("Rehearse pending migrations")
    assert step < GATE.index("- name: Preview pending migrations") < GATE.index("- name: Apply pending migrations")
    block = GATE[step:GATE.index("- name: Preview pending migrations")]
    assert "if:" not in block                                          # runs in dry-run and apply
    assert 'GATE_MODE: ${{ inputs.mode }}' in block and '--mode "${GATE_MODE}"' in block
