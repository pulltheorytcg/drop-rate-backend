"""Picture and price coverage (7 Dec 2026): founder only, read only, held rows first."""
from __future__ import annotations

import re
from pathlib import Path

from app import coverage as cv
from app.access_control import require_platform_admin_request

ROOT = Path(__file__).resolve().parents[1]


def test_route_is_founder_only_read_only_and_registered():
    assert any(getattr(d, "dependency", None) is require_platform_admin_request for d in cv.router.dependencies)
    assert {route.path for route in cv.router.routes} == {"/api/v1/founder/library/coverage"}
    assert all(route.methods == {"GET"} for route in cv.router.routes)
    source = (ROOT / "backend/app/coverage.py").read_text(encoding="utf-8")
    assert "readonly_snapshot=True" in source and "await require_platform_admin(connection)" in source
    assert "app.include_router(coverage_router)" in (ROOT / "backend/app/main.py").read_text(encoding="utf-8")
    html = (ROOT / "backend/app/static/owner.html").read_text(encoding="utf-8")
    assert '<script src="/assets/founder-coverage.js?v=' in html
    assert "founder-coverage.cjs" in (ROOT / "tests/ui/package.json").read_text(encoding="utf-8")


def test_query_is_a_select_held_first_and_same_language():
    lowered = cv.COVERAGE_SQL.lower()
    assert lowered.strip().startswith("with")
    for word in ("insert", "update", "delete", "truncate", "alter", "drop", "create", "grant"):
        assert not re.search(rf"\b{word}\b", lowered), word
    assert "order by held desc, total desc" in cv.COVERAGE_SQL
    assert "status not in ('WITHDRAWN', 'SOLD')" in cv.COVERAGE_SQL
    # A linked picture or quote counts only in the catalogue item's own language.
    assert "r.language = p.language" in cv.COVERAGE_SQL
    assert "x.provider_language = p.language" in cv.COVERAGE_SQL
    # Bridged or reference-only quotes are not a price.
    assert "physical_valuation_eligible', 'true') <> 'false'" in cv.COVERAGE_SQL


def test_summarise_splits_held_from_catalogue_only():
    rows = [{"held": True, "total": 10, "no_picture": 1, "no_price": 4, "neither": 1},
            {"held": True, "total": 5, "no_picture": 0, "no_price": 2, "neither": 0},
            {"held": False, "total": 780, "no_picture": 780, "no_price": 779, "neither": 779}]
    assert cv.summarise(rows) == {
        "held": {"total": 15, "no_picture": 1, "no_price": 6, "neither": 1},
        "catalogue_only": {"total": 780, "no_picture": 780, "no_price": 779, "neither": 779}}


def test_books_hidden_as_out_of_scope_are_not_counted_as_a_gap():
    assert "where pr.identity_status is distinct from 'HIDDEN_OUT_OF_SCOPE'" in cv.COVERAGE_SQL
