"""REVIEW links checked by printing (7 Dec 2026): exact counts, no deletes; founders' pick list read only."""
from __future__ import annotations

import re
from pathlib import Path

from app import printing_pick as pick
from app.access_control import require_platform_admin_request

ROOT = Path(__file__).resolve().parents[1]
SQL = (ROOT / "database/migrations/20261207070000_review_links_printing_check.sql").read_text(encoding="utf-8")
BODY = "\n".join(line for line in SQL.splitlines() if not line.lstrip().startswith("--"))


def test_migration_changes_exactly_the_approved_rows_and_refuses_otherwise():
    assert not re.search(r"\b(delete|drop|truncate)\b", BODY, re.I)
    verified, rejected, added = (re.findall(r"\('[0-9a-f-]{36}'::uuid, '([^']+)'\)", part)
                                 for part in re.split(r"get diagnostics \w+ = row_count;", BODY)[:3])
    assert verified == ["SV4a-009", "SV3-020", "SV4M-027", "SV8a-054"]
    assert rejected == ["OP06-035", "OP06-107", "OP06-119", "OP07-026", "OP07-029", "OP08-118", "OP09-048", "OP09-072", "ST16-004"]
    assert added == ["OP06-107_r1", "OP07-026_r1", "OP07-029_r1", "OP08-118_r1", "OP09-048_r1", "OP09-072_r1"]
    assert "if verified <> 4 or rejected <> 9 or added <> 6 then" in BODY
    assert "insert into tcg.audit_events" in BODY
    # The three ambiguous PRB numbers and the McDonald's promo are never relinked here.
    for left in ("OP06-035_", "OP06-119_", "ST16-004_", "P-101"):
        assert left not in BODY, left


def test_pick_list_is_founder_only_read_only_and_registered():
    assert any(getattr(d, "dependency", None) is require_platform_admin_request for d in pick.router.dependencies)
    # The list and the finish list are read only; the one write is the founder's pick (7 Dec 2026).
    assert {(route.path, tuple(sorted(route.methods))) for route in pick.router.routes} == {
        ("/api/v1/founder/library/needs-printing-pick", ("GET",)),
        ("/api/v1/founder/library/finish-pick", ("GET",)),
        ("/api/v1/founder/library/printing-pick", ("POST",))}
    sql = pick.PICK_SQL.lower()
    assert sql.strip().startswith("select") and "match_status = 'review'" in sql
    for word in ("insert", "update", "delete", "truncate", "alter", "drop", "create", "grant"):
        assert not re.search(rf"\b{word}\b", sql), word
    source = (ROOT / "backend/app/printing_pick.py").read_text(encoding="utf-8")
    assert "readonly_snapshot=True" in source and "await require_platform_admin(connection)" in source
    assert "app.include_router(printing_pick_router)" in (ROOT / "backend/app/main.py").read_text(encoding="utf-8")
    assert '<script src="/assets/founder-printing-pick.js?v=' in (ROOT / "backend/app/static/owner.html").read_text(encoding="utf-8")
    assert "founder-printing-pick.cjs" in (ROOT / "tests/ui/package.json").read_text(encoding="utf-8")
