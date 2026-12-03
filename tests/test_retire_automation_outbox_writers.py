"""The automation outbox writers are retired because no dispatcher reads them.

See database/migrations/20261204090000_retire_unread_automation_outbox_writers.sql.
These checks are static (no database): the migration must drop exactly the
four writer triggers, keep the trigger functions (so the change can be
reversed), keep the outbox health alert, and only offer an exact-row, audited,
owner-run way to resolve pending rows.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS = ROOT / "database" / "migrations"
NAME = "20261204090000_retire_unread_automation_outbox_writers.sql"
SQL = (MIGRATIONS / NAME).read_text(encoding="utf-8")
LOWER = SQL.lower()

WRITER_TRIGGERS = {
    ("inventory_items_emit_approved_event_insert", "tcg.inventory_items"),
    ("inventory_items_emit_approved_event_update", "tcg.inventory_items"),
    ("import_batches_emit_committed_event_insert", "tcg.import_batches"),
    ("import_batches_emit_committed_event_update", "tcg.import_batches"),
}


def _code_only(sql: str) -> str:
    return "\n".join(line.split("--", 1)[0] for line in sql.splitlines()).lower()


CODE = _code_only(SQL)


def test_migration_version_is_unique():
    versions = [p.name.split("_", 1)[0] for p in MIGRATIONS.glob("*.sql")]
    assert versions.count(NAME.split("_", 1)[0]) == 1


def test_drops_exactly_the_four_writer_triggers():
    dropped = set(
        re.findall(r"drop trigger if exists\s+(\w+)\s+on\s+([\w.]+)", CODE)
    )
    assert dropped == WRITER_TRIGGERS


def test_keeps_outbox_table_functions_and_health_alert():
    assert "drop table" not in CODE
    assert "drop function" not in CODE
    assert "check_automation_outbox_health" not in CODE
    assert "action_required_items" not in CODE
    assert "delete from" not in CODE


def test_supersede_is_exact_audited_and_not_granted_to_the_app():
    assert "create or replace function tcg.supersede_undeliverable_automation_events(" in CODE
    assert "p_event_ids uuid[]" in CODE
    assert "ae.status='pending'" in CODE
    assert "for update" in CODE
    assert "every listed event must exist and still be pending" in CODE
    assert "insert into tcg.audit_events(" in CODE
    assert "'automation_event_superseded'" in CODE
    assert "grant " not in CODE
    assert re.search(
        r"revoke all on function tcg\.supersede_undeliverable_automation_events\(uuid\[\],text,text\)\s+from anon, authenticated, service_role, tcg_api, tcg_auditor",
        CODE,
    )


def test_only_pending_rows_change_and_status_moves_to_superseded():
    update = CODE[CODE.index("update tcg.automation_events"):]
    update = update[: update.index(";")]
    assert "status='superseded'" in update
    assert "and status='pending'" in update
