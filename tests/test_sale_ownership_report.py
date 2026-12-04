"""The founder sale-ownership report: flags and wiring (the database journey is sale_ownership_postgres.py)."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from app import sale_ownership_report as report

ROOT = Path(__file__).resolve().parents[1]
A, B = uuid4(), uuid4()


def unit(**overrides):
    row = {"source": "SHOPIFY", "credited_owner_id": A, "copy_owner_id": A, "ledger_owner_ids": [str(A)],
           "shopify_line_item_id": "620001", "net_sale_minor": 300, "has_sale_line": True}
    row.update(overrides)
    return row


def test_a_unit_on_its_copys_owner_has_no_flags():
    assert report.unit_flags(unit()) == []
    assert report.unit_flags(unit(source="EBAY", shopify_line_item_id=None)) == []


def test_each_way_a_sale_can_miss_its_owner_is_flagged():
    assert report.unit_flags(unit(ledger_owner_ids=[str(A), str(B)])) == ["LEDGER_OWNER_MISMATCH"]
    assert report.unit_flags(unit(copy_owner_id=B)) == ["COPY_OWNER_CHANGED"]
    assert report.unit_flags(unit(shopify_line_item_id=None)) == ["NO_SHOPIFY_ALLOCATION"]
    assert report.unit_flags(unit(has_sale_line=False)) == ["NO_SALE_LINE"]
    assert report.unit_flags(unit(net_sale_minor=0, has_sale_line=False)) == []


class Conn:
    def __init__(self, units, unrecorded, unmanaged=()):
        self.units, self.unrecorded, self.unmanaged = units, unrecorded, list(unmanaged)

    async def fetch(self, sql, *args):
        assert args == (90,)
        return {report.UNITS_SQL: self.units, report.UNRECORDED_SQL: self.unrecorded,
                report.UNMANAGED_SQL: self.unmanaged}[sql]


def test_the_report_is_ok_only_when_nothing_is_flagged_or_unrecorded():
    ok = asyncio.run(report.ownership_report(Conn([unit()], [])))
    assert ok["ok"] and ok["flagged"] == []
    bad = asyncio.run(report.ownership_report(Conn([unit(), unit(copy_owner_id=B)], [])))
    assert not bad["ok"] and len(bad["flagged"]) == 1
    lost = asyncio.run(report.ownership_report(Conn([unit()], [{
        "topic": "orders/paid", "order_reference": "1", "error_code": "SKU_MISMATCH",
        "received_at": datetime(2026, 12, 5, tzinfo=timezone.utc)}])))
    assert not lost["ok"] and lost["unrecorded_orders"][0]["error_code"] == "SKU_MISMATCH"


def test_the_queries_read_only_and_cover_failed_orders_never_recorded():
    for sql in (report.UNITS_SQL, report.UNRECORDED_SQL):
        lowered = sql.lower()
        assert "insert " not in lowered and "update " not in lowered and "delete " not in lowered
    unrecorded = " ".join(report.UNRECORDED_SQL.split())
    assert "e.status='FAILED' and e.topic in ('orders/paid','orders/create')" in unrecorded
    assert "later.status='PROCESSED'" in unrecorded and "o.source_reference=e.resource_id" in unrecorded


def test_the_route_is_founder_only_and_registered_last():
    from app.access_control import require_platform_admin_request
    route = next(r for r in report.router.routes if r.path == "/api/v1/founder/sales/ownership")
    assert any(getattr(d.dependency, "__name__", "") == require_platform_admin_request.__name__
               for d in route.dependencies)
    main = (ROOT / "backend/app/main.py").read_text(encoding="utf-8")
    assert "app.include_router(sale_ownership_report_router)" in main


def test_the_allocation_rule_it_reports_is_the_pipelines():
    pipeline = (ROOT / "backend/app/shopify_pipeline.py").read_text(encoding="utf-8")
    assert pipeline.count("order by sil.allocation_priority, sil.linked_at, sil.inventory_id") == 1
    assert "order by soil.allocation_index" in pipeline


def test_unmanaged_lines_are_listed_and_an_open_one_is_not_ok():
    line = {"status": "OPEN", "order_reference": "9", "line_item_id": "77700002", "sku": "X-1",
            "whole_order": True, "created_at": datetime(2026, 12, 5, tzinfo=timezone.utc)}
    out = asyncio.run(report.ownership_report(Conn([unit()], [], [line])))
    assert not out["ok"] and out["unmanaged_lines"][0]["flags"] == ["UNMANAGED_LINE"]
    handled = asyncio.run(report.ownership_report(Conn([unit()], [], [{**line, "status": "RESOLVED"}])))
    assert handled["ok"] and len(handled["unmanaged_lines"]) == 1
    assert "a.code='SHOPIFY_UNMANAGED_ORDER_LINE'" in report.UNMANAGED_SQL


def test_the_pipeline_alerts_unmanaged_lines_on_paid_orders_only():
    pipeline = (ROOT / "backend/app/shopify_pipeline.py").read_text(encoding="utf-8")
    paid = pipeline.split("async def _process_paid_order(", 1)[1].split(chr(10) + "async def ", 1)[0]
    assert paid.count("await flag_unmanaged_lines(") == 2
    assert "whole_order=True" in paid and "whole_order=False" in paid
    created = pipeline.split("async def _process_created_order(", 1)[1].split(chr(10) + "async def ", 1)[0]
    assert "flag_unmanaged_lines" not in created
