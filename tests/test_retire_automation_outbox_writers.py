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


# --- Guard: the outbox must not get a writer again while no dispatcher runs ---
#
# The ops monitor failed for days because messages were written that nothing
# delivered. A later migration or app change that starts writing again would
# bring the same failure back 30 minutes after the first message. Re-adding a
# writer is allowed only together with a deployed dispatcher: follow the
# deployment order in docs/AUTOMATION_DISPATCHER_HEARTBEAT.md, then update
# DISPATCHER_DEPLOYED below in the same change.

DISPATCHER_DEPLOYED = False
RETIRED_VERSION = NAME.split("_", 1)[0]
APP_DIRS = (ROOT / "backend" / "app", ROOT / "backend" / "scripts")
WRITER_PATTERNS = (
    re.compile(r"enqueue_automation_event\s*\("),
    re.compile(r"insert\s+into\s+tcg\.automation_events\b"),
    re.compile(r"execute\s+function\s+tcg\.emit_(inventory_approved|import_committed)_event"),
)


def _later_migrations():
    for path in sorted(MIGRATIONS.glob("*.sql")):
        if path.name.split("_", 1)[0] > RETIRED_VERSION:
            yield path


def test_no_later_migration_adds_an_outbox_writer_without_a_dispatcher():
    if DISPATCHER_DEPLOYED:
        return
    offenders = []
    for path in _later_migrations():
        code = _code_only(path.read_text(encoding="utf-8"))
        for pattern in WRITER_PATTERNS:
            if pattern.search(code):
                offenders.append(f"{path.name}: {pattern.pattern}")
    assert not offenders, (
        "tcg.automation_events has no dispatcher, so nothing would deliver these "
        "messages and the operations monitor would fail. Offenders: "
        + "; ".join(offenders)
    )


def test_no_app_code_writes_to_the_outbox_without_a_dispatcher():
    if DISPATCHER_DEPLOYED:
        return
    offenders = []
    for folder in APP_DIRS:
        for path in folder.rglob("*.py"):
            if path.name == "run_automation_dispatcher.py":
                continue
            text = path.read_text(encoding="utf-8").lower()
            for pattern in (WRITER_PATTERNS[0], WRITER_PATTERNS[1]):
                if pattern.search(text):
                    offenders.append(f"{path.relative_to(ROOT)}: {pattern.pattern}")
    assert not offenders, (
        "App code writes automation outbox messages but no dispatcher is deployed: "
        + "; ".join(offenders)
    )
