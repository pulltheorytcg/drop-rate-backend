"""Every table these modules read is readable by the app's role, and every function they call is granted to it.

Found live on 15 Dec 2026: the duplicate-row report read tcg.audit_events, on which the app's role
tcg_api has no SELECT in production (tests/fixtures/tcg_api_production_grants.json), and answered 500
(InsufficientPrivilegeError 42501). Test databases grant SELECT broadly, and
tests/test_app_writes_match_grants.py checks writes and row locks only, so nothing caught it.

This covers the modules of the 14-15 Dec work, including the English listing-name read (LIBRARY_SQL)
that the Shopify, eBay and Whatnot selling paths now run: a privilege error there would stop a sale.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "backend" / "app"
MIGRATIONS = ROOT / "database" / "migrations"
GRANTS = json.loads((ROOT / "tests" / "fixtures" / "tcg_api_production_grants.json").read_text(encoding="utf-8"))

MODULES = (
    "duplicate_row_repoint.py",
    "listing_names.py",
    "listing_names_report.py",
    "unlinked_stock_links.py",
    "inventory_catalogue_reference.py",  # PRODUCTS_SQL, read by unlinked_stock_links.load_plan
    "shopify_seo_resync.py",             # CANDIDATES_SQL, read by listing_names_report
)
READ = re.compile(r"\b(?:from|join)\s+(tcg(?:_private)?\.[a-z_][a-z0-9_]*)\b(?!\s*\()", re.I)
CALL = re.compile(r"\b(tcg(?:_private)?\.[a-z_][a-z0-9_]*)\s*\(", re.I)


def _sql_strings(source: str) -> str:
    """Only the string literals (SQL lives there); comments and docstring prose about tables are left out."""
    import ast
    tree = ast.parse(source)
    docstrings = {id(node.body[0].value) for node in ast.walk(tree)
                  if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                  and node.body and isinstance(node.body[0], ast.Expr)
                  and isinstance(node.body[0].value, ast.Constant) and isinstance(node.body[0].value.value, str)}
    return "\n".join(node.value for node in ast.walk(tree)
                     if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings)


def reads(module: str) -> set[str]:
    return {m.lower() for m in READ.findall(_sql_strings((APP / module).read_text(encoding="utf-8")))}


def calls(module: str) -> set[str]:
    sql = _sql_strings((APP / module).read_text(encoding="utf-8"))
    # "insert into tcg.table(columns)" names a table, not a function.
    return {m.group(1).lower() for m in CALL.finditer(sql)
            if not re.search(r"\binto\s*$", sql[max(0, m.start() - 12):m.start()], re.I)}


def granted_functions() -> set[str]:
    found = set()
    for path in MIGRATIONS.glob("*.sql"):
        for name in re.findall(r"grant\s+execute\s+on\s+function\s+(tcg(?:_private)?\.\w+)\s*\([^)]*\)\s+to\s+[^;]*\btcg_api\b",
                               path.read_text(encoding="utf-8"), re.I):
            found.add(name.lower())
    return found


# Functions callable by every role (PostgreSQL's default EXECUTE for PUBLIC was never revoked on them).
PUBLIC_FUNCTIONS = {"tcg.current_user_id", "tcg.current_access_role"}


@pytest.mark.parametrize("module", MODULES)
def test_every_table_read_is_selectable_by_tcg_api(module):
    tables = reads(module)
    assert tables, module
    missing = sorted(t for t in tables if "s" not in str(GRANTS.get(t, "")).split())
    assert not missing, f"{module} reads {missing}; tcg_api has no SELECT in production"


@pytest.mark.parametrize("module", MODULES)
def test_every_function_called_is_granted_to_tcg_api(module):
    missing = sorted(calls(module) - granted_functions() - PUBLIC_FUNCTIONS)
    assert not missing, f"{module} calls {missing}; no migration grants EXECUTE to tcg_api"


def test_the_audit_table_stays_unreadable_and_the_report_reads_history_through_the_function():
    assert "s" not in str(GRANTS.get("tcg.audit_events", "")).split()
    assert "tcg.audit_events" not in reads("duplicate_row_repoint.py")
    assert "tcg.repointed_copies" in calls("duplicate_row_repoint.py")
    sql = (MIGRATIONS / "20261215160000_repointed_copies_history.sql").read_text(encoding="utf-8")
    assert "security definer" in sql and "<> 'PLATFORM_ADMIN'" in sql
    assert "grant select" not in sql.lower()


def test_the_selling_path_library_read_needs_only_selectable_tables():
    from app.listing_names import LIBRARY_SQL
    tables = {m.lower() for m in READ.findall(LIBRARY_SQL)}
    assert tables == {"tcg.reference_sets", "tcg.reference_cards", "tcg.provider_catalogue_mappings"}
    assert all("s" in GRANTS[t].split() for t in tables)


def test_the_check_sees_an_unreadable_table():
    assert "tcg.audit_events" in {m.lower() for m in READ.findall("select 1 from tcg.audit_events a")}
    assert "tcg.repointed_copies" not in {m.lower() for m in READ.findall("from tcg.repointed_copies($1)")}
