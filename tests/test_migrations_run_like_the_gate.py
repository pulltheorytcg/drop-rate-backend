"""Every migration must run the way the production gate runs it: statement by statement.

4 Dec 2026: 20261205160000 failed at the gate with "LOCK TABLE can only be
used in transaction blocks" although its CI test passed, because the test sent
the whole file as one simple query (one implicit transaction). Any statement
that needs a transaction block must sit between an explicit begin and commit.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from migration_statements import closes, needs_transaction_block, opens, statements

ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS = sorted((ROOT / "database" / "migrations").glob("*.sql"))


def _outside_block(sql: str) -> list[str]:
    inside, bad = False, []
    for statement in statements(sql):
        if opens(statement):
            inside = True
        elif closes(statement):
            inside = False
        elif needs_transaction_block(statement) and not inside:
            bad.append(" ".join(statement.split())[:80])
    return bad


@pytest.mark.parametrize("path", MIGRATIONS, ids=lambda p: p.name)
def test_no_statement_needs_a_transaction_the_gate_does_not_open(path):
    assert not _outside_block(path.read_text(encoding="utf-8")), path.name


def test_the_ledger_guard_now_opens_its_own_transaction():
    sql = (ROOT / "database/migrations/20261205160000_ledger_line_owner_matches_order_item.sql").read_text(
        encoding="utf-8")
    parts = statements(sql)
    assert opens(parts[0]) and closes(parts[-1])
    assert parts[1].lower().startswith("lock table tcg.financial_ledger_entries")


def test_the_splitter_keeps_function_bodies_strings_and_comments_whole():
    sql = """
    -- a comment; with a semicolon
    begin;
    lock table t in share mode;
    create function f() returns void language plpgsql as $$ begin perform 1; perform 2; end; $$;
    select 'a;b', "x;y" /* c;d */;
    do $body$ begin raise notice 'x;'; end $body$;
    commit;
    """
    parts = statements(sql)
    assert len(parts) == 6, parts
    assert parts[2].count("perform") == 2 and parts[4].startswith("do $body$")
    assert _outside_block(sql) == []
    assert _outside_block("lock table t in share mode;") == ["lock table t in share mode"]
