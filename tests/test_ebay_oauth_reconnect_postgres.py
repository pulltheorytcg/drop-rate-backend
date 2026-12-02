"""Run the reconnect's real SQL against the real connection-table migration.

Uses the optional disposable PostgreSQL (PGlite) runtime; skipped without it.
The app role here has no rights on the audit table, as in production: the
table's own trigger is the only way a reason reaches the audit trail.
"""
import ast
import inspect
import re
from pathlib import Path

from app.ebay_oauth import SAVED_SELECTION_NOT_LISTED, _persist_seller_connection
from test_book_connector_import import run_sql


ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS = [
    ROOT / "database/migrations/20260926152429_ebay_seller_oauth_connection.sql",
    ROOT / "database/migrations/20260926153316_fix_ebay_oauth_callback_rls.sql",
]
OWNER = "11111111-1111-1111-1111-111111111111"
ACTOR = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
ATTEMPT = "ebay-oauth:33333333-3333-3333-3333-333333333333"


def _statements() -> dict[str, str]:
    found = {}
    for node in ast.walk(ast.parse(inspect.getsource(_persist_seller_connection))):
        if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
            continue
        text = node.value.strip()
        if text.startswith("select id,status"):
            found["read"] = text
        elif text.startswith("update tcg.ebay_seller_connections"):
            found["erase"] = text
        elif text.startswith("insert into tcg.ebay_seller_connections"):
            found["upsert"] = text
    assert set(found) == {"read", "erase", "upsert"}
    return found


def _literal(value) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    return "'" + str(value).replace("'", "''") + "'"


def _bind(sql: str, *args) -> str:
    return re.sub(r"\$(\d+)", lambda m: _literal(args[int(m[1]) - 1]), sql)


def _as_app(*statements: str) -> str:
    return (
        "begin; set local role tcg_api;"
        f" select set_config('tcg.user_id','{ACTOR}',true);"
        f" select set_config('tcg.request_id','{ATTEMPT}',true);\n"
        + ";\n".join(statements) + "; commit;"
    )


def _upsert(sql: str, status, payment, fulfillment, returns, location, error=None) -> str:
    return _bind(
        sql, OWNER, ACTOR, "EBAY_GB", "ciphertext-not-a-token", "{scope-a,scope-b}",
        status, payment, fulfillment, returns, location, error,
    )


SETUP = f"""
    create role anon; create role authenticated; create role tcg_api;
    grant usage on schema tcg to tcg_api;
    create schema auth;
    create table auth.users(id uuid primary key);
    create table tcg.owners(id uuid primary key);
    insert into auth.users values ('{ACTOR}');
    insert into tcg.owners values ('{OWNER}');
    grant select on tcg.owners to tcg_api;
    create table tcg.audit_events(
        id bigint generated always as identity primary key,
        occurred_at timestamptz not null default clock_timestamp(),
        actor text not null, request_id text, action text not null,
        entity_type text not null, entity_id uuid not null,
        old_values jsonb, new_values jsonb);
    alter table tcg.audit_events enable row level security;
    alter table tcg.audit_events force row level security;
    {MIGRATIONS[0].read_text()}
    {MIGRATIONS[1].read_text()}
"""


def test_reconnect_sql_keeps_then_erases_one_choice_with_an_audited_reason(tmp_path):
    sql = _statements()
    saved = ("pay-2", "ship-2", "return-2", "warehouse-b")
    steps = [
        # Earlier, working connection.
        _as_app(_upsert(sql["upsert"], "READY", *saved)),
        # Reconnect, first write: read under lock, rewrite the same choices.
        _as_app(_bind(sql["read"], OWNER), _upsert(sql["upsert"], "CONNECTED", *saved)),
        # eBay no longer lists the postage policy: erase only that, with a reason.
        _as_app(
            _bind(sql["erase"], OWNER, False, True, False, False, SAVED_SELECTION_NOT_LISTED),
            _upsert(sql["upsert"], "ACTION_REQUIRED", "pay-2", None, "return-2",
                    "warehouse-b", "SELLER_CONFIGURATION_SELECTION_REQUIRED"),
        ),
    ]
    result = run_sql(tmp_path, steps, setup=SETUP, inspect="""
        select action, actor, request_id,
               old_values->>'fulfillment_policy_id' as old_shipping,
               new_values->>'fulfillment_policy_id' as new_shipping,
               new_values->>'payment_policy_id' as payment,
               new_values->>'return_policy_id' as returns,
               new_values->>'merchant_location_key' as location,
               new_values->>'status' as status,
               new_values->>'last_error_code' as reason,
               new_values ? 'refresh_token_ciphertext' as token_in_audit
        from tcg.audit_events order by id
    """)
    assert all(step["ok"] for step in result["results"]), result["results"]
    audit = result["inspected"]
    assert [row["action"] for row in audit] == ["INSERT", "UPDATE", "UPDATE", "UPDATE"]
    # Every change is attributed to the person and the reconnect attempt.
    assert {row["actor"] for row in audit} == {ACTOR}
    assert {row["request_id"] for row in audit} == {ATTEMPT}
    assert not any(row["token_in_audit"] for row in audit)

    first_write, erased, final = audit[1], audit[2], audit[3]
    assert (first_write["old_shipping"], first_write["new_shipping"]) == ("ship-2", "ship-2")
    assert first_write["status"] == "CONNECTED"

    assert (erased["old_shipping"], erased["new_shipping"]) == ("ship-2", None)
    assert erased["reason"] == SAVED_SELECTION_NOT_LISTED
    assert (erased["payment"], erased["returns"], erased["location"]) == (
        "pay-2", "return-2", "warehouse-b"
    )

    assert final["status"] == "ACTION_REQUIRED"
    assert final["reason"] == "SELLER_CONFIGURATION_SELECTION_REQUIRED"
    assert (final["payment"], final["new_shipping"]) == ("pay-2", None)


def test_app_role_cannot_write_or_read_the_audit_table_directly(tmp_path):
    result = run_sql(tmp_path, [
        _as_app("insert into tcg.audit_events(actor,action,entity_type,entity_id)"
                f" values ('x','X','X','{OWNER}')"),
        _as_app("select count(*) from tcg.audit_events"),
    ], setup=SETUP, inspect="select count(*)::int as n from tcg.audit_events")
    assert [step["ok"] for step in result["results"]] == [False, False]
    assert result["inspected"] == [{"n": 0}]
