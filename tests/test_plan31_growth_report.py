"""Plan 31: founders' growth page (growth_report.py, founder-growth.js, migration)."""

from __future__ import annotations

import asyncio
import re
from contextlib import asynccontextmanager
from pathlib import Path

from app import growth_report as gr

ROOT = Path(__file__).parents[1]
MIGRATION = ROOT / "database" / "migrations" / "20261213200000_store_growth_snapshot.sql"
PANEL = ROOT / "backend" / "app" / "static" / "founder-growth.js"


class Client:
    def __init__(self, scopes=("read_products", "read_reports"), fail=False, parse_errors=None):
        self.scopes, self.fail, self.parse_errors = scopes, fail, parse_errors
        self.queries = []

    @asynccontextmanager
    async def session(self):
        yield self

    async def graphql(self, *, query, variables=None):
        if self.fail:
            raise RuntimeError("Shopify down")
        if "currentAppInstallation" in query:
            return {"currentAppInstallation": {"accessScopes": [{"handle": s} for s in self.scopes]}}
        q = variables["q"]
        self.queries.append(q)
        if self.parse_errors:
            return {"shopifyqlQuery": {"tableData": None, "parseErrors": self.parse_errors}}
        if q.startswith("FROM sessions"):
            row = {"sessions": "67", "sessions_with_cart_additions": "3",
                   "sessions_that_reached_checkout": "4", "sessions_that_completed_checkout": "1"}
        else:
            row = {"orders": "1", "total_sales": "12.5", "average_order_value": "12.5"}
        return {"shopifyqlQuery": {"tableData": {"columns": [{"name": k} for k in row], "rows": [row]},
                                   "parseErrors": []}}


def test_shop_figures_read_sessions_and_sales_for_the_period():
    client = Client()
    shop = asyncio.run(gr.shop_figures(client, 30))
    assert shop["status"] == "OK" and shop["sessions"] == 67 and shop["total_sales"] == 12.5
    assert all("SINCE -30d" in q for q in client.queries)


def test_missing_read_reports_is_named_and_nothing_else_is_asked():
    client = Client(scopes=("read_products",))
    assert asyncio.run(gr.shop_figures(client, 30)) == {"status": "NEEDS_READ_REPORTS"}
    assert client.queries == []


def test_shopify_failure_or_refused_query_never_breaks_the_page():
    assert asyncio.run(gr.shop_figures(Client(fail=True), 30)) == {"status": "UNAVAILABLE"}
    assert asyncio.run(gr.shop_figures(Client(parse_errors=["Column Not Found"]), 30)) == {"status": "UNAVAILABLE"}


TARGETS = {"monthly_target_gbp": 100, "stock_value_gbp_next": 50, "visits_next": 20, "basket_rate_next": 0.1,
           "ladder": [{"rung": 0, "monthly_sales_gbp": 0, "signs": "start"},
                      {"rung": 1, "monthly_sales_gbp": 10, "signs": "first"},
                      {"rung": 2, "monthly_sales_gbp": 100, "signs": "top"}]}


def test_targets_come_only_from_the_server_setting(monkeypatch):
    monkeypatch.delenv("TCG_GROWTH_TARGETS", raising=False)
    assert gr.growth_targets() == {}
    monkeypatch.setenv("TCG_GROWTH_TARGETS", "not json")
    assert gr.growth_targets() == {}
    monkeypatch.setenv("TCG_GROWTH_TARGETS", '{"monthly_target_gbp": 100}')
    assert gr.growth_targets() == {"monthly_target_gbp": 100}


def test_ladder_scales_the_period_to_a_month_and_names_the_next_rung():
    zero = gr.ladder_position(0, 30, TARGETS)
    assert zero["rung"] == 0 and zero["next"]["rung"] == 1
    assert gr.ladder_position(5, 15, TARGETS)["rung"] == 1          # 5 in 15 days = 10 a month
    top = gr.ladder_position(120, 30, TARGETS)
    assert top["rung"] == 2 and top["next"] is None and top["share_of_target"] == 1.2
    bare = gr.ladder_position(120, 30, {})
    assert bare["rung"] is None and bare["share_of_target"] is None


def test_first_limit_walks_the_chain_with_the_servers_targets():
    shop = {"status": "OK", "sessions": 10, "sessions_with_cart_additions": 1}
    assert gr.tightest_limit(shop, {"stock_value_minor": 1_000}, TARGETS)["stage"] == "STOCK"
    rich = {"stock_value_minor": 10_000}
    assert gr.tightest_limit(shop, rich, TARGETS)["stage"] == "VISITS"
    assert gr.tightest_limit({"status": "NEEDS_READ_REPORTS"}, rich, TARGETS)["stage"] == "MEASUREMENT"
    busy = {"status": "OK", "sessions": 50, "sessions_with_cart_additions": 1}
    assert gr.tightest_limit(busy, rich, TARGETS)["stage"] == "BASKETS"
    assert gr.tightest_limit(busy, rich, {})["stage"] == "NOT_SET"


def test_no_business_figures_in_the_code():
    for path in (ROOT / "backend" / "app" / "growth_report.py", PANEL):
        text = path.read_text(encoding="utf-8")
        assert re.search(r"\d,\d{3}|\d_\d{3}", text) is None  # no thousands figures: targets live on the server


def test_snapshot_is_founders_only_and_read_only():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert "if not tcg.is_platform_admin() then" in sql
    assert "stable" in sql and "security definer" in sql
    body = sql.split("begin;", 1)[1].lower()
    for write in ("insert into", "update tcg.", "delete from"):
        assert write not in body
    assert "grant execute on function tcg_private.store_growth_snapshot(integer) to tcg_api" in sql


def test_panel_writes_text_only():
    js = PANEL.read_text(encoding="utf-8")
    assert "/api/v1/founder/growth?days=30" in js
    assert "innerHTML" not in js and "insertAdjacentHTML" not in js
