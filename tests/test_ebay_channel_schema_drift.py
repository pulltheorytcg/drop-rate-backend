"""The eBay channel PostgreSQL tests must build the schema production has (review of PR #1204, finding F).

tests/ebay_channel_schema.py builds the schema from the production snapshot
(tests/fixtures/shopify_order_schema.sql) plus the real migrations, and adds
two small hand-written stand-in tables. These checks fail when that set-up
drifts from production:

* every stand-in column exists, with the same type, in the real migrations;
* every migration that touches the eBay tables the tests use is applied by the
  helper (or is one it deliberately takes a single function from);
* no migration newer than the snapshot alters a snapshot table unless the
  helper applies it (otherwise the snapshot must be refreshed);
* the helper applies its migrations in date order and they all exist.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

import ebay_channel_schema as helper

ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS = ROOT / "database" / "migrations"
FIXTURE = ROOT / "tests" / "fixtures" / "shopify_order_schema.sql"
# The snapshot was read from production on 29 Nov 2026 (header of the fixture).
SNAPSHOT_BEFORE = "20261129000000"
EBAY_TABLES = ("ebay_inventory_links", "ebay_order_item_links", "ebay_webhook_events", "ebay_fee_checks")

_TYPES = {"timestamptz": "timestamp with time zone", "bool": "boolean", "int": "integer", "int4": "integer",
          "int8": "bigint"}


def _norm(sql_type: str) -> str:
    text = " ".join(sql_type.lower().split())
    for long_form in ("timestamp with time zone", "double precision", "character varying"):
        if text.startswith(long_form):
            return long_form
    first = re.split(r"[\s(]", text, maxsplit=1)[0]
    return _TYPES.get(first, first)


def _strip_comments(sql: str) -> str:
    return re.sub(r"--[^\n]*", "", sql)


def _columns_of_create(body: str) -> dict[str, str]:
    columns: dict[str, str] = {}
    depth, part, parts = 0, "", []
    for char in body:
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        if char == "," and depth == 0:
            parts.append(part)
            part = ""
        else:
            part += char
    parts.append(part)
    for raw in parts:
        words = raw.strip().split(None, 1)
        if len(words) < 2 or words[0].lower() in {"constraint", "check", "unique", "primary", "foreign", "exclude"}:
            continue
        columns[words[0].strip('"').lower()] = _norm(words[1])
    return columns


def _create_body(sql: str, table: str) -> str | None:
    match = re.search(rf"create\s+table\s+(?:if\s+not\s+exists\s+)?tcg\.{table}\s*\(", sql, re.I)
    if not match:
        return None
    depth, start = 1, match.end()
    for index in range(start, len(sql)):
        if sql[index] == "(":
            depth += 1
        elif sql[index] == ")":
            depth -= 1
            if depth == 0:
                return sql[start:index]
    raise AssertionError(f"unterminated create table {table}")


def migration_columns(table: str) -> dict[str, str]:
    """Columns of tcg.<table> after replaying every create/add/drop column in the migrations, in order."""

    columns: dict[str, str] = {}
    for path in sorted(MIGRATIONS.glob("*.sql")):
        sql = _strip_comments(path.read_text(encoding="utf-8"))
        body = _create_body(sql, table)
        if body is not None:
            columns.update(_columns_of_create(body))
        for statement in re.findall(rf"alter\s+table\s+(?:if\s+exists\s+)?(?:only\s+)?tcg\.{table}\b(.*?);",
                                    sql, re.I | re.S):
            for name, sql_type in re.findall(r"add\s+column\s+(?:if\s+not\s+exists\s+)?(\w+)\s+([\w ]+(?:\(\d+(?:,\s*\d+)?\))?)",
                                             statement, re.I):
                columns[name.lower()] = _norm(sql_type)
            for name in re.findall(r"drop\s+column\s+(?:if\s+exists\s+)?(\w+)", statement, re.I):
                columns.pop(name.lower(), None)
    return columns


def stand_in_tables() -> dict[str, dict[str, str]]:
    tables = {}
    for match in re.finditer(r"create\s+table\s+tcg\.(\w+)\s*\(", helper.STAND_INS, re.I):
        tables[match.group(1).lower()] = _columns_of_create(_create_body(helper.STAND_INS, match.group(1)))
    return tables


def helper_migrations() -> list[str]:
    return [*helper.EBAY_MIGRATIONS, helper.FULFILMENTS_MIGRATION, helper.FEE_CHECKS_MIGRATION,
            helper.RESTORE_MIGRATION, helper.WHATNOT_MIGRATION, helper.WHATNOT_SHOPIFY_MIGRATION,
            helper.LEDGER_OWNER_GUARD_MIGRATION, helper.KOREAN_MIGRATION]


def fixture_tables() -> set[str]:
    return {name.lower() for name in re.findall(r"create\s+table\s+tcg\.(\w+)", FIXTURE.read_text(encoding="utf-8"),
                                                re.I)}


def test_stand_in_tables_are_named_and_small():
    tables = stand_in_tables()
    # The three library tables (15 Dec 2026) are what listing_names.LIBRARY_SQL reads on the eBay and
    # Whatnot listing paths; empty in the fixture, columns checked against production below.
    assert set(tables) == {"shopify_shipping_profiles", "media_assets", "provider_catalogue_mappings",
                           "reference_sets", "reference_cards"}
    assert not set(tables) & fixture_tables()


@pytest.mark.parametrize("table", sorted(stand_in_tables()))
def test_every_stand_in_column_exists_in_production_with_the_same_type(table):
    real = migration_columns(table)
    assert real, f"no migration creates tcg.{table}"
    for column, sql_type in stand_in_tables()[table].items():
        assert column in real, f"tcg.{table}.{column} is not in the migrations"
        assert real[column] == sql_type, f"tcg.{table}.{column}: stand-in {sql_type}, production {real[column]}"


def test_helper_migrations_exist_and_run_in_date_order():
    names = helper_migrations()
    for name in [*names, helper.MAIN_RESTORE_SOURCE]:
        assert (MIGRATIONS / name).is_file(), name
    assert list(helper.EBAY_MIGRATIONS) == sorted(helper.EBAY_MIGRATIONS)


# Migrations that only READ an eBay table (an existence check), never create, alter or write it.
# They need not run in the eBay fixture; the test below proves they stay read-only.
READ_ONLY_READERS = {
    # tcg.set_inventory_finish refuses to move a copy that has any channel link (7 Dec 2026).
    "20261207080000_library_variant_finish.sql",
    # The library variant backfill leaves out cards with any channel link (7 Dec 2026).
    "20261207090000_library_variant_backfill.sql",
    # The Korean Ninja Spinner correction refuses while any copy has a live eBay link (11 Dec 2026).
    "20261209190000_ninja_spinner_korean.sql",
    # tcg.repoint_copy_to_linked_row refuses a copy with an eBay or Whatnot link (15 Dec 2026).
    "20261215140000_repoint_duplicate_row_stock.sql",
}


def test_every_migration_touching_the_ebay_tables_is_applied_by_the_helper():
    applied = set(helper_migrations())
    taken_in_part = {helper.MAIN_RESTORE_SOURCE}  # only tcg.ebay_restore_ready is copied from it
    pattern = re.compile(rf"tcg\.({'|'.join(EBAY_TABLES)})\b", re.I)
    missing = [path.name for path in sorted(MIGRATIONS.glob("*.sql"))
               if pattern.search(_strip_comments(path.read_text(encoding="utf-8")))
               and path.name not in applied | taken_in_part | READ_ONLY_READERS]
    assert not missing, f"tests/ebay_channel_schema.py does not apply {missing}"


def test_read_only_readers_never_change_an_ebay_table():
    tables = "|".join(EBAY_TABLES)
    writes = re.compile(rf"(insert\s+into|update|delete\s+from|alter\s+table|truncate|drop\s+table|"
                        rf"create\s+(?:or\s+replace\s+)?trigger\s+\w+\s+[^;]*?\s+on)\s+(?:only\s+)?tcg\.({tables})\b",
                        re.I | re.S)
    for name in READ_ONLY_READERS:
        sql = _strip_comments((MIGRATIONS / name).read_text(encoding="utf-8"))
        assert not writes.search(sql), name
        assert re.search(rf"exists\s*\(\s*select\s+1\s+from\s+tcg\.({tables})\b", sql, re.I), name


def test_no_newer_migration_changes_a_snapshot_table_behind_the_tests_back():
    applied = set(helper_migrations())
    tables = "|".join(sorted(fixture_tables()))
    changes = re.compile(
        rf"(alter\s+table\s+(?:if\s+exists\s+)?(?:only\s+)?tcg\.({tables})\b"
        rf"|create\s+(?:or\s+replace\s+)?trigger\s+\w+\s+[^;]*?\s+on\s+tcg\.({tables})\b)", re.I | re.S)
    stale = [path.name for path in sorted(MIGRATIONS.glob("*.sql"))
             if path.name[:14] >= SNAPSHOT_BEFORE and path.name not in applied
             and changes.search(_strip_comments(path.read_text(encoding="utf-8")))]
    assert not stale, (f"{stale} change tables in tests/fixtures/shopify_order_schema.sql: refresh the snapshot "
                       "from production or apply the migration in tests/ebay_channel_schema.py")


def test_the_drift_checks_notice_a_drifted_column(monkeypatch):
    monkeypatch.setattr(helper, "STAND_INS", helper.STAND_INS.replace("profile_key text", "profile_key integer"))
    real = migration_columns("shopify_shipping_profiles")
    assert stand_in_tables()["shopify_shipping_profiles"]["profile_key"] != real["profile_key"]


def test_the_new_fee_checks_table_is_built_from_its_migration():
    columns = migration_columns("ebay_fee_checks")
    for name in ("order_id", "last_status", "attempts", "next_check_at", "given_up_at", "next_recheck_at",
                 "recheck_stopped_at"):
        assert name in columns, name
