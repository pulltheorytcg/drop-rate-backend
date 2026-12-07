"""Read-only founder alerts about sold cards (8 Dec 2026): sold but not posted after 7 days; a paid
order cancelled without a refund while its card is still SOLD. Show only: nothing else changes."""
from __future__ import annotations

import asyncio
import re
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from app import channel_alerts, sale_alerts

ROOT = Path(__file__).resolve().parents[1]
ACTOR = uuid4()


def row(ref, code="INV-1"):
    return {"order_item_id": uuid4(), "order_id": uuid4(), "source": "EBAY", "order_ref": ref,
            "placed_at": datetime(2026, 11, 29, tzinfo=timezone.utc), "inventory_id": uuid4(), "inventory_code": code}


class Connection:
    def __init__(self, rows, existing=()):
        self.rows, self.existing, self.queries = rows, list(existing), []

    async def fetch(self, sql, *args):
        self.queries.append(sql)
        if sql == sale_alerts.OPEN_SQL:
            return [r for r in self.existing if r["dedupe_key"].startswith(args[0].lower() + ":")]
        return self.rows.get(sql, [])


def wire(monkeypatch, connection):
    raised, cleared = [], []

    @asynccontextmanager
    async def open_(pool, actor, request_id, **kwargs):
        assert kwargs.get("readonly_snapshot") is True, "the scan only reads"
        yield connection

    async def admin(_):
        return None

    async def raise_(pool, code, reference, *, metadata=None):
        raised.append((code, reference, metadata))
        return True

    async def clear(pool, code, reference):
        cleared.append((code, reference))

    monkeypatch.setattr(sale_alerts, "user_connection", open_)
    monkeypatch.setattr(sale_alerts, "require_platform_admin", admin)
    monkeypatch.setattr(sale_alerts, "raise_channel_alert", raise_)
    monkeypatch.setattr(sale_alerts, "clear_channel_alert", clear)
    return raised, cleared


@pytest.fixture(autouse=True)
def default_switches(monkeypatch):
    monkeypatch.delenv(sale_alerts.NOT_POSTED_SETTING, raising=False)
    monkeypatch.delenv(sale_alerts.CANCELLED_SETTING, raising=False)


def test_unposted_sales_are_raised_once_and_dismissed_ones_stay_dismissed(monkeypatch):
    a, b, c = row("04-15507-22232", "INV-A"), row("11-15492-78916", "INV-B"), row("26-15467-82964", "INV-C")
    key = lambda r: channel_alerts._dedupe_key(channel_alerts.SALE_NOT_POSTED, sale_alerts.reference(r))
    connection = Connection({sale_alerts.NOT_POSTED_SQL: [a, b, c]},
                            existing=[{"dedupe_key": key(b), "status": "OPEN"},
                                      {"dedupe_key": key(c), "status": "DISMISSED"}])
    raised, cleared = wire(monkeypatch, connection)
    counts = asyncio.run(sale_alerts.run_sale_alerts("pool", ACTOR))
    assert [(code, ref) for code, ref, _ in raised] == [(channel_alerts.SALE_NOT_POSTED, "04-15507-22232 · INV-A")]
    assert raised[0][2]["read_only"] is True and raised[0][2]["inventory_code"] == "INV-A"
    assert cleared == []
    assert counts["not_posted_found"] == 3 and counts["not_posted_dismissed_kept"] == 1


def test_an_alert_closes_by_itself_once_the_card_is_posted(monkeypatch):
    gone = channel_alerts._dedupe_key(channel_alerts.SALE_NOT_POSTED, "11-15492-78916 · INV-B")
    connection = Connection({sale_alerts.NOT_POSTED_SQL: []}, existing=[{"dedupe_key": gone, "status": "OPEN"}])
    raised, cleared = wire(monkeypatch, connection)
    asyncio.run(sale_alerts.run_sale_alerts("pool", ACTOR))
    assert raised == [] and cleared == [(channel_alerts.SALE_NOT_POSTED, "11-15492-78916 · INV-B")]


def test_a_paid_order_cancelled_without_a_refund_is_raised(monkeypatch):
    connection = Connection({sale_alerts.CANCELLED_SQL: [row("#1006", "INV-Z")]})
    raised, _ = wire(monkeypatch, connection)
    asyncio.run(sale_alerts.run_sale_alerts("pool", ACTOR))
    assert (channel_alerts.PAID_ORDER_CANCELLED_NOT_REFUNDED, "#1006 · INV-Z") in [(c, r) for c, r, _ in raised]


@pytest.mark.parametrize("value, expected", [(None, True), ("", True), ("false", False), ("OFF", False),
                                             ("true", True), ("maybe", True), ("0", False)])
def test_switches_are_fail_safe(monkeypatch, caplog, value, expected):
    if value is None:
        monkeypatch.delenv("X_SWITCH", raising=False)
    else:
        monkeypatch.setenv("X_SWITCH", value)
    with caplog.at_level("WARNING"):
        assert sale_alerts.switch("X_SWITCH") is expected
    assert ("SETTING_INVALID_FALLBACK" in caplog.text) is (value == "maybe")


def test_switched_off_reads_nothing(monkeypatch):
    monkeypatch.setenv(sale_alerts.NOT_POSTED_SETTING, "false")
    monkeypatch.setenv(sale_alerts.CANCELLED_SETTING, "false")
    connection = Connection({})
    raised, cleared = wire(monkeypatch, connection)
    assert asyncio.run(sale_alerts.run_sale_alerts("pool", ACTOR)) == {}
    assert connection.queries == [] and raised == [] and cleared == []


def test_the_checks_only_read_and_hold_nothing():
    for sql in (sale_alerts.NOT_POSTED_SQL, sale_alerts.CANCELLED_SQL, sale_alerts.OPEN_SQL):
        lowered = sql.lower()
        assert lowered.strip().startswith("select")
        for word in ("insert", "update", "delete", "truncate", "alter", "drop", "create", "grant"):
            assert not re.search(rf"\b{word}\b", lowered), word
    assert "o.status in ('PAID', 'PARTIALLY_REFUNDED')" in sale_alerts.NOT_POSTED_SQL
    assert "f.posted_at is null" in sale_alerts.NOT_POSTED_SQL and "i.status = 'SOLD'" in sale_alerts.NOT_POSTED_SQL
    assert "o.status = 'CANCELLED'" in sale_alerts.CANCELLED_SQL
    assert "not exists (select 1 from tcg.refund_events" in sale_alerts.CANCELLED_SQL
    # Show only: neither code holds a release or a payout.
    for code in (channel_alerts.SALE_NOT_POSTED, channel_alerts.PAID_ORDER_CANCELLED_NOT_REFUNDED):
        assert code not in channel_alerts.ORDER_HOLD_CODES
        assert code in channel_alerts._ALERTS
    source = (ROOT / "backend/app/sale_alerts.py").read_text(encoding="utf-8")
    for forbidden in ("financial_ledger", "set_inventory", "allocation", "store_price", "sync_state"):
        assert forbidden not in source.split('"""', 2)[2], forbidden


def test_it_runs_hourly_in_the_funds_release_loop_as_its_own_stage():
    source = (ROOT / "backend/app/funds_release.py").read_text(encoding="utf-8")
    assert '("SALE_ALERTS", run_sale_alerts)' in source
