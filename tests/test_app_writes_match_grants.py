"""Every write and row lock in the app's SQL must be one production lets ``tcg_api`` make.

The app connects as ``tcg_api`` (``app.db.user_connection`` only sets
``tcg.user_id`` and ``tcg.request_id``; it never switches role). Test databases
often grant more than production, so a statement that passes every test can
still be refused in production with InsufficientPrivilegeError. On 2 Dec 2026
that was true of four inserts into ``tcg.audit_events`` (payout approved,
rejected and sent; Shopify orphan-draft delete): only database triggers may
write there. They now call narrow SECURITY DEFINER writers
(``tcg.record_*_audit(...)``, migration 20261202200000_app_audit_writers.sql).
A function call is not a table write, so this test allows it; the function's
own checks are tested in tests/app_audit_writers_postgres.py.

This test reads every string constant in ``backend/app`` and finds
``insert into``, ``update``, ``delete from`` and row locks (``for update`` /
``for no key update`` / ``for share`` / ``for key share``, which PostgreSQL
allows only with UPDATE privilege) on ``tcg.`` and ``tcg_private.`` tables.
Each must be allowed by ``tests/fixtures/tcg_api_production_grants.json``:

    insert -> i (table) or icol (column-level INSERT; the columns are checked in
              the migration, see KNOWN_COLUMN_INSERTS)
    update -> u or ucol
    delete -> d
    lock   -> u or ucol

SQL inside security-definer database functions lives in migrations, not in
``backend/app``, and runs as the function owner, so it is not scanned; a
``create function`` string in app code is skipped for the same reason. Table
names built at run time (``tcg.{table}``) cannot be read and are not checked.

Refreshing the snapshot (needed when a migration adds a table the app writes,
or changes a grant): run this read-only query on production and replace the
table entries in the fixture with its result, keeping ``_comment`` and its date
up to date::

    select json_object_agg(t, privs order by t) from (
      select format('%s.%s', n.nspname, c.relname) t, concat_ws(' ',
        case when has_table_privilege('tcg_api', c.oid, 'SELECT') then 's' end,
        case when has_table_privilege('tcg_api', c.oid, 'INSERT') then 'i' end,
        case when has_table_privilege('tcg_api', c.oid, 'UPDATE') then 'u' end,
        case when has_table_privilege('tcg_api', c.oid, 'DELETE') then 'd' end,
        case when has_any_column_privilege('tcg_api', c.oid, 'UPDATE') then 'ucol' end,
        case when not has_table_privilege('tcg_api', c.oid, 'INSERT')
              and has_any_column_privilege('tcg_api', c.oid, 'INSERT') then 'icol' end) privs
      from pg_class c join pg_namespace n on n.oid = c.relnamespace
      where n.nspname in ('tcg','tcg_private') and c.relkind in ('r','p')) x;

A new table only reaches production once its migration is applied, so refresh
after applying it.
"""
from __future__ import annotations

import ast
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "backend" / "app"
SNAPSHOT = ROOT / "tests" / "fixtures" / "tcg_api_production_grants.json"

# Writes the table-level snapshot alone cannot clear, with the reason each is safe.
# The two marketing specialist tables have column-level INSERT grants only
# (migration 20261004133308_marketing_specialists_v1.sql). The app's inserts
# name exactly the granted columns; test_column_level_inserts_name_only_granted_columns
# below keeps that true.
# The two social post tables are the same shape (migration 20261225120000_social_posts_v1.sql,
# not yet applied: their snapshot entries say so and must be confirmed after applying).
KNOWN_COLUMN_INSERTS = {
    "tcg.marketing_specialist_jobs": {"id", "revision", "created_by", "input", "input_sha256"},
    "tcg.marketing_specialist_runs": {"job_id", "revision", "stage", "created_by", "input", "input_sha256",
                                      "prompt_version", "prompt_sha256", "model"},
    "tcg.social_posts": {"created_by", "post_date", "revision", "post_type", "content", "content_sha256"},
    "tcg.social_post_decisions": {"post_id", "content_sha256", "decision", "decided_by", "note"},
}
MARKETING_MIGRATION = "20261004133308_marketing_specialists_v1.sql"
SOCIAL_POSTS_MIGRATION = "20261225120000_social_posts_v1.sql"
# The migration that holds each column-level table's grants.
GRANTING_MIGRATION = {
    "tcg.marketing_specialist_jobs": MARKETING_MIGRATION,
    "tcg.marketing_specialist_runs": MARKETING_MIGRATION,
    "tcg.social_posts": SOCIAL_POSTS_MIGRATION,
    "tcg.social_post_decisions": SOCIAL_POSTS_MIGRATION,
}

# UPDATE on named columns only (no table UPDATE): the app may set only these.
# tcg.marketing_specialist_runs: the result columns; the immutability trigger
# additionally refuses any change once a run is terminal.
# test_column_level_updates_set_only_granted_columns keeps this true.
KNOWN_COLUMN_UPDATES = {
    "tcg.marketing_specialist_runs": {"state", "output", "output_sha256", "usage", "finished_at"},
}
# Tables where tcg_api has no UPDATE at all; any app UPDATE is refused.
NO_UPDATE = {"tcg.marketing_specialist_jobs", "tcg.social_posts", "tcg.social_post_decisions"}


def _migration(table: str) -> str:
    return (ROOT / "database" / "migrations" / GRANTING_MIGRATION[table]).read_text(encoding="utf-8").lower()

_NAME = r"[a-z_][a-z0-9_]*"
WRITE = re.compile(rf"\b(insert\s+into|update|delete\s+from)\s+((?:tcg|tcg_private)\.{_NAME})", re.IGNORECASE)
INSERT_COLUMNS = re.compile(rf"\binsert\s+into\s+((?:tcg|tcg_private)\.{_NAME})\s*\(([^)]*)\)", re.IGNORECASE)
LOCK = re.compile(
    rf"\bfor\s+(?:update|no\s+key\s+update|share|key\s+share)\b(?:\s+of\s+({_NAME}(?:\s*,\s*{_NAME})*))?",
    re.IGNORECASE)
# The alias is read in a lookahead so "from tcg.a join tcg.b" still sees tcg.b.
TABLE = re.compile(rf"\b(?:from|join)\s+((?:tcg|tcg_private)\.({_NAME}))\b(?=(?:\s+(?:as\s+)?({_NAME}))?)",
                   re.IGNORECASE)
NOT_ALIASES = {"on", "where", "join", "left", "right", "inner", "outer", "cross", "full", "using", "order", "group",
               "limit", "for", "union", "returning", "set", "values", "and", "or", "lateral", "natural", "having",
               "offset", "window", "except", "intersect", "skip", "nowait"}
UPDATE_SET = re.compile(rf"\bupdate\s+((?:tcg|tcg_private)\.{_NAME})(?:\s+(?:as\s+)?{_NAME})?\s+set\s+(.*?)"
                        r"(?=\bwhere\b|\breturning\b|\bfrom\b|$)", re.IGNORECASE | re.DOTALL)
DEFINES_FUNCTION = re.compile(r"\bcreate\s+(?:or\s+replace\s+)?function\b", re.IGNORECASE)


def _set_columns(assignments: str) -> set[str]:
    """Target columns of an UPDATE ... SET list (string literals and nested brackets ignored)."""
    text = re.sub(r"'(?:[^']|'')*'", "''", assignments)
    parts, depth, current = [], 0, ""
    for char in text:
        depth += char == "("
        depth -= char == ")"
        if char == "," and depth == 0:
            parts.append(current)
            current = ""
        else:
            current += char
    parts.append(current)
    columns = set()
    for part in parts:
        target = part.split("=", 1)[0].strip().lower()
        if target.startswith("("):  # set (a, b) = (...)
            columns |= {c.strip() for c in target.strip("()").split(",")}
        elif target:
            columns.add(target)
    return columns


def _updates(sql: str) -> list[tuple[str, set[str]]]:
    return [(table.lower(), _set_columns(assignments)) for table, assignments in UPDATE_SET.findall(sql)]


def _grants() -> dict[str, set[str]]:
    data = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    return {table: set(privs.split()) for table, privs in data.items() if not table.startswith("_")}


def _docstrings(tree: ast.AST) -> set[int]:
    ids = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                ids.add(id(first.value))
    return ids


def _sql_strings():
    for path in sorted(APP.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        skip = _docstrings(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip:
                sql = re.sub(r"--[^\n]*", "", node.value)
                if ("tcg." in sql or "tcg_private." in sql) and not DEFINES_FUNCTION.search(sql):
                    yield path.relative_to(ROOT).as_posix(), node.lineno, sql


def _locked_tables(sql: str) -> set[str]:
    aliases: dict[str, str] = {}
    tables: set[str] = set()
    for qualified, bare, alias in TABLE.findall(sql):
        qualified = qualified.lower()
        tables.add(qualified)
        aliases[bare.lower()] = qualified
        if alias and alias.lower() not in NOT_ALIASES:
            aliases[alias.lower()] = qualified
    locked: set[str] = set()
    for match in LOCK.finditer(sql):
        targets = match.group(1)
        if targets is None:
            locked |= tables  # a bare FOR UPDATE locks every table in the query
        else:
            locked |= {aliases.get(name.strip().lower(), name.strip().lower()) for name in targets.split(",")}
    return locked


def _needs(sql: str) -> list[tuple[str, str]]:
    """(verb, schema.table) for every write and row lock in one statement."""
    found = [(verb.split()[0].lower(), table.lower()) for verb, table in WRITE.findall(sql)]
    found += [("lock", table) for table in _locked_tables(sql) if "." in table]
    return found


def _allowed(verb: str, privs: set[str]) -> bool:
    if verb == "insert":
        return "i" in privs or "icol" in privs
    if verb in {"update", "lock"}:
        return bool({"u", "ucol"} & privs)
    if verb == "delete":
        return "d" in privs
    raise AssertionError(verb)


def test_snapshot_says_how_and_when_it_was_read():
    data = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    assert "2 Dec 2026" in data["_comment"] and "has_table_privilege" in data["_comment"]
    grants = _grants()
    assert grants["tcg.audit_events"] == set()  # only triggers and tcg_auditor write there
    assert {"s", "i"} <= grants["tcg.marketplace_audit_events"]


def test_scanner_reads_writes_aliases_and_locks():
    assert _needs("insert into tcg.audit_events(actor) values($1)") == [("insert", "tcg.audit_events")]
    assert _needs("update tcg.orders set x=1 where id=$1") == [("update", "tcg.orders")]
    assert _needs("insert into tcg.a(id) values(1) on conflict (id) do update set id=excluded.id") \
        == [("insert", "tcg.a")]
    assert _needs("delete from tcg_private.r2_first_catalogue_links where id=$1") \
        == [("delete", "tcg_private.r2_first_catalogue_links")]
    assert _needs("select 1 from tcg.order_items oi join tcg.orders o on o.id=oi.order_id for update of oi") \
        == [("lock", "tcg.order_items")]
    assert _needs("select 1 from tcg.orders o -- x\n for share of o") == [("lock", "tcg.orders")]
    assert sorted(_needs("select 1 from tcg.a join tcg.b on true for update")) \
        == [("lock", "tcg.a"), ("lock", "tcg.b")]
    assert _allowed("lock", {"s", "i", "ucol"}) and not _allowed("lock", {"s", "i"})
    assert not _allowed("insert", set()) and not _allowed("delete", {"s", "i", "u", "ucol"})
    # SECURITY DEFINER audit writers are function calls, not table writes.
    assert _needs("select tcg.record_stripe_payout_approved_audit($1,$2,$3::jsonb,$4::jsonb)") == []


def test_every_app_write_and_row_lock_is_granted_in_production():
    grants = _grants()
    offenders, missing = [], []
    for path, line, sql in _sql_strings():
        for verb, table in _needs(sql):
            if table not in grants:
                missing.append(f"{path}:{line} {verb} {table}")
            elif not _allowed(verb, grants[table]):
                offenders.append(f"{path}:{line} {verb} {table} (tcg_api has: {' '.join(sorted(grants[table])) or 'nothing'})")
    assert not missing, (
        "App SQL writes or locks tables that are not in tests/fixtures/tcg_api_production_grants.json. "
        "Apply the migration, then refresh the snapshot with the query in this test's docstring:\n"
        + "\n".join(missing))
    assert not offenders, (
        "Production would refuse these statements: tcg_api lacks the privilege. Use a table the app may "
        "write (audit rows: a tcg.record_*_audit writer or tcg.marketplace_audit_events), or add a grant "
        "in a migration:\n"
        + "\n".join(offenders))


def test_column_level_inserts_name_only_granted_columns():
    grants = _grants()
    for table, columns in KNOWN_COLUMN_INSERTS.items():
        granted = re.search(rf"grant insert\(([^)]*)\) on {re.escape(table)} to tcg_api", _migration(table))
        assert granted and {c.strip() for c in granted.group(1).split(",")} == columns, table
    for path, line, sql in _sql_strings():
        for table, columns in INSERT_COLUMNS.findall(sql):
            table = table.lower()
            privs = grants.get(table, set())
            if "i" in privs or "icol" not in privs:
                continue
            assert table in KNOWN_COLUMN_INSERTS, f"{path}:{line} column-level insert into {table}: list its columns"
            named = {c.strip().lower() for c in columns.split(",")}
            assert named <= KNOWN_COLUMN_INSERTS[table], f"{path}:{line} inserts ungranted columns into {table}"
    for table in KNOWN_COLUMN_INSERTS:
        assert "icol" in grants[table], f"{table} no longer has only column-level INSERT; update this test"


def test_update_set_parser():
    assert _updates("update tcg.a set x=1, y=coalesce(y, 'a,b=c') where id=$1") == [("tcg.a", {"x", "y"})]
    assert _updates(
        "update tcg.marketing_specialist_runs set state='UNKNOWN',output_sha256=$2,"
        "output='{\"error_code\":\"W\"}'::jsonb,finished_at=now() where created_by=$1 returning *"
    ) == [("tcg.marketing_specialist_runs", {"state", "output_sha256", "output", "finished_at"})]
    assert _updates("update tcg.a t set (x, y) = (1, 2) from tcg.b where t.id=b.id") == [("tcg.a", {"x", "y"})]


def test_column_level_updates_set_only_granted_columns():
    grants = _grants()
    for table, columns in KNOWN_COLUMN_UPDATES.items():
        granted = re.search(rf"grant update\(([^)]*)\) on {re.escape(table)} to tcg_api", _migration(table))
        assert granted and {c.strip() for c in granted.group(1).split(",")} == columns, table
        assert "ucol" in grants[table] and "u" not in grants[table], table
    for table in NO_UPDATE:
        assert not {"u", "ucol"} & grants[table], table
        assert not re.search(rf"grant[^;]*\bupdate\b[^;]*\bon\s+(?:table\s+)?{re.escape(table)}\b", _migration(table))
    seen = set()
    for path, line, sql in _sql_strings():
        for table, columns in _updates(sql):
            if table in NO_UPDATE:
                raise AssertionError(f"{path}:{line} updates {table}; tcg_api has no UPDATE on it")
            if table in KNOWN_COLUMN_UPDATES:
                seen.add(table)
                extra = columns - KNOWN_COLUMN_UPDATES[table]
                assert columns and not extra, f"{path}:{line} sets ungranted columns {sorted(extra)} on {table}"
    assert seen == set(KNOWN_COLUMN_UPDATES), "the app no longer updates these tables; drop the entries"
