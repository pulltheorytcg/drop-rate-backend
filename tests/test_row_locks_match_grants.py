"""Row locks in the app's SQL must be on tables the app role may update.

PostgreSQL needs UPDATE privilege (on at least one column) before it will lock a
row with FOR UPDATE / FOR NO KEY UPDATE / FOR SHARE / FOR KEY SHARE. The finance
foundation migration revokes UPDATE on two tables from ``tcg_api``, so a lock on
either is refused in production with InsufficientPrivilegeError, even though a
test database that grants more lets it through. That is how the eBay fee
backfill report and the manual refund route failed on 2 Dec 2026.

This test reads every query string in ``backend/app`` that takes a row lock and
fails if the lock can reach one of those tables.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "backend" / "app"
MIGRATION = ROOT / "database" / "migrations" / "202609230008_founder_finance_foundation.sql"

# Tables tcg_api may not UPDATE at all (see the migration below).
NOT_UPDATABLE = {"order_items", "financial_ledger_entries"}

LOCK = re.compile(r"\bfor\s+(?:update|no\s+key\s+update|share|key\s+share)\b(?:\s+of\s+([a-z_][a-z0-9_]*(?:\s*,\s*[a-z_][a-z0-9_]*)*))?",
                  re.IGNORECASE)
TABLE = re.compile(r"\b(?:from|join)\s+tcg\.([a-z_][a-z0-9_]*)(?:\s+(?:as\s+)?([a-z_][a-z0-9_]*))?", re.IGNORECASE)
NOT_ALIASES = {"on", "where", "join", "left", "right", "inner", "outer", "cross", "full", "using", "order", "group",
               "limit", "for", "union", "returning", "set", "values", "and", "or", "lateral", "natural", "having"}


def _strings(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.lineno, node.value


def _locked_tables(sql: str) -> set[str]:
    without_comments = re.sub(r"--[^\n]*", "", sql)
    aliases: dict[str, str] = {}
    tables: set[str] = set()
    for table, alias in TABLE.findall(without_comments):
        table = table.lower()
        tables.add(table)
        aliases[table] = table
        if alias and alias.lower() not in NOT_ALIASES:
            aliases[alias.lower()] = table
    locked: set[str] = set()
    for match in LOCK.finditer(without_comments):
        targets = match.group(1)
        if targets is None:
            locked |= tables  # a bare FOR UPDATE locks every table in the query
        else:
            locked |= {aliases.get(name.strip().lower(), name.strip().lower()) for name in targets.split(",")}
    return locked


def test_the_migration_still_revokes_update_on_these_tables():
    text = MIGRATION.read_text(encoding="utf-8").lower()
    assert "revoke update on tcg.order_items, tcg.financial_ledger_entries from tcg_api" in text


def test_the_scanner_sees_aliases_and_bare_locks():
    assert _locked_tables("select 1 from tcg.order_items oi join tcg.orders o on o.id=oi.order_id for update of oi") \
        == {"order_items"}
    assert _locked_tables("select 1 from tcg.orders o join tcg.order_items oi on oi.order_id=o.id for update of o") \
        == {"orders"}
    assert _locked_tables("select 1 from tcg.order_items where id=$1 for update") == {"order_items"}
    assert _locked_tables("select 1 from tcg.orders o -- for update of oi\n for share of o") == {"orders"}


def test_no_row_lock_reaches_a_table_the_app_may_not_update():
    offenders = []
    for path in sorted(APP.rglob("*.py")):
        for line, sql in _strings(path):
            if not LOCK.search(sql) or "tcg." not in sql:
                continue
            bad = _locked_tables(sql) & NOT_UPDATABLE
            if bad:
                offenders.append(f"{path.relative_to(ROOT)}:{line} locks {sorted(bad)}")
    assert not offenders, "Row locks on tables tcg_api may not update:\n" + "\n".join(offenders)
