"""A founder alert for unpriced stock in Naruto, sports cards and figures (lead decision 6 Dec 2026)."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID, uuid4

from app import source_freshness as fresh
from app import unpriced_other_lines as lines

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 6, 18, 0, tzinfo=timezone.utc)
ACTOR = UUID("11111111-1111-4111-8111-111111111111")
OWNER = uuid4()
NARUTO, FIGURE = uuid4(), uuid4()


class Conn:
    def __init__(self, stock):
        self.stock, self.items, self.upserts = stock, {}, 0

    async def fetch(self, sql, *args):
        if sql is lines.LINES_SQL:
            assert args[0] == NOW
            return self.stock
        assert sql is lines.OPEN_KEYS_SQL and args[0] == OWNER
        return [{"dedupe_key": k} for k, row in self.items.items() if row["status"] == "OPEN"]

    async def fetchrow(self, sql, *args):
        if "insert into tcg.action_required_items" in sql:
            self.upserts += 1
            row = {"dedupe_key": args[6], "code": args[2], "category": args[1], "status": "OPEN", "title": args[7],
                   "metadata": json.loads(args[10])}
            self.items[args[6]] = row
            return row
        assert "update tcg.action_required_items" in sql
        row = self.items.get(args[1])
        if row and row["status"] == "OPEN":
            row["status"] = args[3]
            return row
        return None

    async def fetchval(self, sql, *args):
        if sql == fresh.ADMIN_OWNER_SQL:
            return OWNER
        assert sql == fresh.OPEN_SQL
        row = self.items.get(args[1])
        return 1 if row and row["status"] == "OPEN" else None


def stock_row(inventory_id, **fields):
    return {"inventory_id": inventory_id, "inventory_code": f"INV-{inventory_id.hex[:6]}", "name": "Card",
            "game": None, "product_type": "CARD", "system_code": None, "language": "Chinese", **fields}


def run(conn):
    return asyncio.run(lines.check_and_alert(conn, now=NOW, actor_user_id=ACTOR))


def test_each_unpriced_item_opens_one_item_once_and_closes_when_priced_or_gone():
    conn = Conn([stock_row(NARUTO, game="Naruto Kayou", system_code="NARUTO_KAYOU", name="Naruto SSR"),
                 stock_row(FIGURE, product_type="FIGURE", game="Figures", name="Luffy figure")])
    assert run(conn) == {"unpriced": 2, "opened": 2, "closed": 0}
    naruto = conn.items[f"stock_line_not_priced:{NARUTO}"]
    assert naruto["code"] == lines.CODE and naruto["category"] == "PRICING"
    assert naruto["title"] == "Naruto stock has no price: Naruto SSR"
    assert naruto["metadata"]["language"] == "Chinese"
    assert conn.items[f"stock_line_not_priced:{FIGURE}"]["title"].startswith("Figures stock has no price")
    assert run(conn) == {"unpriced": 2, "opened": 0, "closed": 0} and conn.upserts == 2  # no write every hour
    conn.stock = conn.stock[:1]  # the figure was priced or sold
    assert run(conn) == {"unpriced": 1, "opened": 0, "closed": 1}
    assert conn.items[f"stock_line_not_priced:{FIGURE}"]["status"] == "RESOLVED"


def test_lines_are_named_from_the_system_code_or_the_game():
    assert lines.line_of({"system_code": "NARUTO_BANDAI_LEGACY"}) == "Naruto"
    assert lines.line_of({"system_code": "SPORT_SOCCER", "game": "Sports Cards"}) == "Sports cards"
    assert lines.line_of({"product_type": "FIGURE", "game": "Funko"}) == "Figures"


def test_it_reads_only_calls_no_provider_and_runs_inside_the_hourly_freshness_pass():
    text = (ROOT / "backend/app/unpriced_other_lines.py").read_text(encoding="utf-8")
    for word in ("httpx", "Ebay", "ebay_", "update tcg.inventory", "store_price"):
        assert word not in text.replace("Store Price", "")
    source = (ROOT / "backend/app/catalogue_maintenance.py").read_text(encoding="utf-8")
    helper = source.split("async def freshness_pass(", 1)[1].split("\nasync def ", 1)[0]
    assert "check_unpriced_lines(connection,now=now,actor_user_id=actor)" in helper
    assert helper.count("except Exception") >= 2
