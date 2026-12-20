"""The app may only INSERT into tables the app role ``tcg_api`` has INSERT on.

PostgreSQL refuses an INSERT without the table privilege (42501) before RLS is
even consulted, and the refusal rolls back the whole transaction. Disposable
test databases usually connect as the owner/superuser, so they let such an
insert through and only production fails. That is how four direct inserts into
``tcg.audit_events`` reached main (found 2 Dec 2026): the Shopify orphan-draft
audit, and the Stripe payout approved/rejected/transferred audits. The last
one would have rolled back the PAID/ledger record of a transfer Stripe had
already made.

The app writes to these tables through narrowly scoped SECURITY DEFINER
functions instead (e.g. ``tcg.record_stripe_payout_transferred_audit``).

This test reads every string in ``backend/app`` and fails if one inserts into a
table below. Like ``test_row_locks_match_grants.py``, it is a static guard: it
cannot see SQL assembled at run time from table names.
"""
from __future__ import annotations

import ast
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "backend" / "app"
MIGRATIONS = ROOT / "database" / "migrations"
WRITERS = MIGRATIONS / "20261202200000_app_audit_writers.sql"

# Every tcg table where tcg_api has no INSERT at all, on the table or on any
# column: production read-back on 2 Dec 2026 (20 of 119 tables; it matches
# tests/fixtures/tcg_api_production_grants.json, checked below). If a reviewed
# migration grants tcg_api INSERT on one of these, remove it here in the same
# change; if a new table is created without the grant, add it.
#
# tcg.marketing_specialist_jobs / _runs are deliberately NOT here. A first
# reading used has_table_privilege alone, which is false for them, but
# 20261004133308_marketing_specialists_v1.sql grants INSERT on named columns and
# production has exactly those grants (has_column_privilege, 2 Dec 2026). The
# app's inserts name only granted columns: test_app_writes_match_grants.py
# checks the column lists and tests/marketing_specialist_grants_postgres.py runs
# them as tcg_api with production's grants.
NO_INSERT_FOR_TCG_API = frozenset({
    "audit_events",
    "automation_component_heartbeats",
    "automation_events",
    "automation_heartbeats",
    "collectible_systems",
    "football_listing_prices",   # 20261220100000: written only through security-definer functions
    "football_price_runs",
    "founder_app_accounts",
    "founder_invites",
    "owner_invite_email_events",
    "owner_invites",
    "owner_login_failures",
    "owner_memberships",
    "owners",
    "payout_scheduler_runs",
    "recognition_bench_suspects",   # 20261208150000: seeded by the migration, read-only for the app
    "reference_history_archives",
    "reference_history_r2_archives",
    "reference_market_history",
    "schema_migrations",
    "seller_hub_launch_waitlist",
    "taxonomy_schemas",
    "taxonomy_values",
})

# Known offenders not fixed yet, as (path, table). Each entry must still exist
# (the test fails once it is fixed, so the exception cannot outlive the bug).
# Empty: the two marketing specialist entries were a false positive (see above).
KNOWN_UNFIXED: frozenset[tuple[str, str]] = frozenset()

INSERT = re.compile(r"\binsert\s+into\s+(?:tcg|\"tcg\")\s*\.\s*\"?([a-z_][a-z0-9_]*)\"?", re.IGNORECASE)


def _strings(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.lineno, node.value
        elif isinstance(node, ast.JoinedStr):  # f-strings: scan the literal parts together
            literal = "".join(v.value for v in node.values if isinstance(v, ast.Constant) and isinstance(v.value, str))
            yield node.lineno, literal


def _inserted_tables(sql: str) -> set[str]:
    without_comments = re.sub(r"--[^\n]*", "", sql)
    return {table.lower() for table in INSERT.findall(without_comments)}


def _offenders() -> set[tuple[str, int, str]]:
    found: set[tuple[str, int, str]] = set()
    for path in sorted(APP.rglob("*.py")):
        for line, sql in _strings(path):
            for table in _inserted_tables(sql) & NO_INSERT_FOR_TCG_API:
                found.add((str(path.relative_to(ROOT)), line, table))
    return found


def test_the_scanner_sees_multiline_quoted_and_commented_inserts():
    assert _inserted_tables("insert into tcg.audit_events(actor) values($1)") == {"audit_events"}
    assert _inserted_tables("""
        INSERT   INTO
          tcg.audit_events (
            actor
        ) values ($1)""") == {"audit_events"}
    assert _inserted_tables('insert into "tcg"."audit_events"(actor) values($1)') == {"audit_events"}
    assert _inserted_tables("-- insert into tcg.audit_events\nselect tcg.record_x()") == set()
    assert _inserted_tables("select tcg.record_stripe_payout_transferred_audit($1,$2,$3,$4)") == set()
    assert _inserted_tables("insert into tcg.marketplace_audit_events(owner_id) values($1)") == {
        "marketplace_audit_events"}


def test_app_never_inserts_into_a_table_tcg_api_may_not_insert_into():
    offenders = _offenders()
    unexpected = sorted(o for o in offenders if (o[0], o[2]) not in KNOWN_UNFIXED)
    assert not unexpected, (
        "tcg_api has no INSERT privilege on these tables; production refuses the insert (42501) and rolls back "
        "the transaction. Call a narrowly scoped SECURITY DEFINER function instead:\n"
        + "\n".join(f"{path}:{line} inserts into tcg.{table}" for path, line, table in unexpected)
    )


def test_known_unfixed_entries_are_still_real():
    still_there = {(path, table) for path, _line, table in _offenders()}
    fixed = sorted(KNOWN_UNFIXED - still_there)
    assert not fixed, f"These are fixed; remove them from KNOWN_UNFIXED: {fixed}"


def test_no_insert_list_matches_the_production_grant_snapshot():
    snapshot = json.loads((ROOT / "tests" / "fixtures" / "tcg_api_production_grants.json").read_text(encoding="utf-8"))
    no_insert = {table.removeprefix("tcg.") for table, privs in snapshot.items()
                 if table.startswith("tcg.") and not {"i", "icol"} & set(privs.split())}
    assert no_insert == NO_INSERT_FOR_TCG_API
    for table in ("marketing_specialist_jobs", "marketing_specialist_runs"):
        assert "icol" in snapshot[f"tcg.{table}"].split(), table


def test_no_migration_grants_tcg_api_insert_on_audit_events():
    # The fix is the SECURITY DEFINER writers below, never a broad table grant.
    grant = re.compile(r"grant\s[^;]*\binsert\b[^;]*\bon\s+(?:table\s+)?tcg\.audit_events\b[^;]*\bto\s+[^;]*\btcg_api\b",
                       re.IGNORECASE)
    offenders = [p.name for p in sorted(MIGRATIONS.glob("*.sql")) if grant.search(p.read_text(encoding="utf-8"))]
    assert not offenders, offenders


def test_audit_writers_are_narrow_security_definer_functions():
    sql = WRITERS.read_text(encoding="utf-8").lower()
    bodies = re.split(r"create or replace function ", sql)[1:]
    expected = {
        "tcg.record_shopify_orphan_draft_deleted_audit": ("'shopify_orphan_draft_deleted'", "'inventory_item'",
                                                          "tcg.shopify_publication_user_allowed(v_owner_id, v_user_id)"),
        "tcg.record_stripe_payout_approved_audit": ("'stripe_payout_approved'", "'payout_request'",
                                                    "tcg.is_platform_admin()"),
        "tcg.record_stripe_payout_rejected_audit": ("'stripe_payout_rejected'", "'payout_request'",
                                                    "tcg.is_platform_admin()"),
        "tcg.record_stripe_payout_transferred_audit": ("'stripe_payout_transferred'", "'payout_request'",
                                                       "tcg.is_platform_admin()"),
    }
    seen = set()
    for body in bodies:
        name = body.split("(", 1)[0].strip()
        action, entity, role_check = expected[name]
        seen.add(name)
        assert "security definer" in body and "set search_path = pg_catalog, tcg" in body, name
        assert "v_user_id uuid := tcg.current_user_id();" in body, name
        assert "if v_user_id is null then" in body, name
        assert role_check in body, name
        assert "p_actor" not in body, f"{name}: the actor comes from the session, never the caller"
        assert body.count("insert into tcg.audit_events") == 1, name
        assert f"v_user_id::text,\n        nullif(p_request_id, ''),\n        {action},\n        {entity}," in body, name
        assert f"revoke all on function {name}(" in sql and f"grant execute on function {name}(" in sql, name
    assert seen == set(expected)
    assert "from public, anon, authenticated, service_role" in sql
    assert re.search(r"\bgrant\s+(?:insert|all)\b[^;]*\bon\s+(?:table\s+)?tcg\.", sql) is None


def test_the_payout_paths_call_the_writers():
    pipeline = (APP / "shopify_pipeline.py").read_text(encoding="utf-8")
    payouts = (APP / "payout_execution.py").read_text(encoding="utf-8")
    stripe = (APP / "stripe_connect.py").read_text(encoding="utf-8")
    assert "tcg.record_shopify_orphan_draft_deleted_audit(" in pipeline
    assert "tcg.record_stripe_payout_transferred_audit(" in payouts
    assert "tcg.record_stripe_payout_approved_audit(" in stripe
    assert "tcg.record_stripe_payout_rejected_audit(" in stripe
