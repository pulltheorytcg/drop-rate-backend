"""The ledger-owner guard migration: install check first, then the trigger (journey: ledger_owner_guard_postgres.py)."""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SQL = (ROOT / "database/migrations/20261205160000_ledger_line_owner_matches_order_item.sql").read_text(encoding="utf-8")


def _code(sql: str) -> str:
    return "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))


def test_it_locks_then_proves_existing_rows_before_creating_anything():
    code = " ".join(_code(SQL).split())
    lock = code.index("lock table tcg.financial_ledger_entries in share row exclusive mode")
    check = code.index("where le.owner_id is distinct from oi.owner_id")
    refuse = code.index("if mismatched > 0 then raise exception")
    create = code.index("create or replace function tcg.enforce_ledger_order_item_owner()")
    trigger = code.index("create trigger financial_ledger_order_item_owner")
    assert lock < check < refuse < create < trigger


def test_the_trigger_is_before_insert_definer_with_an_empty_search_path_and_no_public_execute():
    code = " ".join(_code(SQL).split())
    assert "before insert on tcg.financial_ledger_entries for each row" in code
    assert "security definer set search_path = ''" in code
    assert "revoke all on function tcg.enforce_ledger_order_item_owner() from public, anon, authenticated" in code
    assert "if new.order_item_id is null then return new" in code
    assert "if new.owner_id is distinct from item_owner then raise exception" in code
    assert "errcode = '23514'" in code


def test_it_only_reads_existing_rows_and_never_changes_them():
    lowered = _code(SQL).lower()
    for word in ("update tcg.", "delete from", "insert into", "alter table", "truncate"):
        assert word not in lowered, word
