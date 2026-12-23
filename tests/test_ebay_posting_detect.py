"""eBay's own shipping record marks a sold eBay card as posted (owner decision 23 Dec 2026)."""
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest

import app.ebay_posting_detect as detect
from app.ebay_sell_client import EbaySellApiError

USER = UUID(int=7)
NOW = datetime(2026, 12, 23, 12, tzinfo=timezone.utc)
PLACED = NOW - timedelta(days=10)


def shipment(line="L1", shipped="2026-12-15T09:30:00.000Z", tracking="AB123456789GB", carrier="ROYAL_MAIL"):
    return {"fulfillmentId": "F1", "shipmentTrackingNumber": tracking, "shippingCarrierCode": carrier,
            "shippedDate": shipped, "lineItems": [{"lineItemId": line, "quantity": 1}]}


def test_line_shipment_needs_the_exact_line_and_a_shipped_date():
    assert detect.line_shipment([shipment()], "L1") == {
        "shipped_at": datetime(2026, 12, 15, 9, 30, tzinfo=timezone.utc),
        "tracking_number": "AB123456789GB", "carrier": "ROYAL_MAIL"}
    assert detect.line_shipment([shipment(line="L2")], "L1") is None  # another line of the same order
    assert detect.line_shipment([shipment(shipped=None)], "L1") is None
    assert detect.line_shipment([shipment(shipped="yesterday")], "L1") is None
    assert detect.line_shipment([shipment(shipped="2026-12-15T09:30:00")], "L1") is None  # no time zone
    for bad in (None, {}, "x", [None, "x", {"lineItems": "L1"}, {"lineItems": [None]}]):
        assert detect.line_shipment(bad, "L1") is None
    # Tracking the table would refuse is dropped; the shipment still counts. Earliest shipment wins.
    odd = detect.line_shipment([shipment(tracking="x!"), shipment(shipped="2026-12-14T08:00:00Z", carrier="")], "L1")
    assert odd == {"shipped_at": datetime(2026, 12, 14, 8, tzinfo=timezone.utc),
                   "tracking_number": "AB123456789GB", "carrier": None}
    assert detect.line_shipment([shipment(tracking="x!")], "L1")["tracking_number"] is None
    legacy = dict(shipment(), shipmentTrackingNumber=None, trackingNumber="ZZ999999")
    assert detect.line_shipment([legacy], "L1")["tracking_number"] == "ZZ999999"


def harness(monkeypatch, waiting, remote, *, on="true"):
    inserted, already, calls = [], set(), []

    class Connection:
        async def fetch(self, sql, *args):
            assert sql == detect.AWAITING_EBAY_POSTING_SQL and args == (50,)
            return waiting

        async def fetchrow(self, sql, *args):
            assert sql.lstrip().startswith("insert into tcg.order_item_fulfilments") and "on conflict" in sql
            if args[0] in already:
                return None
            already.add(args[0])
            inserted.append(args)
            return {"order_item_id": args[0]}

    @asynccontextmanager
    async def connection(pool, user_id, request_id):
        assert user_id == USER
        yield Connection()

    async def require_admin(conn):
        return None

    class Client:
        def __init__(self, owner):
            self.owner = owner

        async def get_shipping_fulfillments(self, order_id):
            calls.append((self.owner, order_id))
            value = remote[order_id]
            if isinstance(value, Exception):
                raise value
            return value

    async def seller_client(pool, settings, *, owner_id=None):
        return Client(owner_id), None

    if on is None:
        monkeypatch.delenv("TCG_EBAY_POSTED_DETECT_ENABLED", raising=False)
    else:
        monkeypatch.setenv("TCG_EBAY_POSTED_DETECT_ENABLED", on)
    monkeypatch.setattr(detect, "user_connection", connection)
    monkeypatch.setattr(detect, "require_platform_admin", require_admin)
    monkeypatch.setattr(detect, "seller_client", seller_client)
    monkeypatch.setattr(detect, "get_settings", lambda: object())
    return inserted, calls


def row(order, line, owner, who="SELF", placed=PLACED):
    return {"order_item_id": uuid4(), "owner_id": owner, "placed_at": placed, "ebay_order_id": order,
            "ebay_line_item_id": line, "who_posts": who}


@pytest.mark.asyncio
async def test_posts_only_lines_ebay_shows_as_shipped(monkeypatch):
    a, b = UUID(int=1), UUID(int=2)
    waiting = [row("O1", "L1", a), row("O1", "L2", a), row("O2", "L3", a), row("O3", "L4", b, who="DROP_RATE"),
               row("O4", "L5", b), row("O5", "", b), row("O6", "L7", a, placed=NOW - timedelta(days=1))]
    remote = {
        "O1": [shipment("L1")],                       # L2 of the same order is not shipped yet
        "O2": [],                                      # nothing shipped
        "O3": [shipment("L4", tracking="bad!")],       # shipped, tracking unusable
        "O4": EbaySellApiError("eBay unavailable"),    # provider failure: left waiting
        "O6": [shipment("L7", shipped="2026-12-01T00:00:00Z")],  # eBay date before the sale: clamped
    }
    inserted, calls = harness(monkeypatch, waiting, remote)
    counts = await detect.detect_posted_from_ebay(object(), USER, "req", now=NOW)
    assert counts == {"waiting": 7, "posted": 3, "unavailable": 2}
    assert calls.count((a, "O1")) == 1, "one eBay read per order, not per line"
    first, drop_rate, clamped = inserted
    assert first == (waiting[0]["order_item_id"], a, "SELF", "ROYAL_MAIL", "AB123456789GB", "SELLER",
                     datetime(2026, 12, 15, 9, 30, tzinfo=timezone.utc), USER)
    assert drop_rate[1:6] == (b, "DROP_RATE", "ROYAL_MAIL", None, None)
    assert clamped[6] == waiting[6]["placed_at"]
    # Retry: nothing is written twice.
    again = await detect.detect_posted_from_ebay(object(), USER, "req", now=NOW)
    assert again["posted"] == 0 and len(inserted) == 3


@pytest.mark.asyncio
async def test_a_future_shipped_date_is_clamped_to_now(monkeypatch):
    waiting = [row("O1", "L1", UUID(int=1))]
    inserted, _ = harness(monkeypatch, waiting, {"O1": [shipment(shipped="2027-01-01T00:00:00Z")]})
    await detect.detect_posted_from_ebay(object(), USER, "req", now=NOW)
    assert inserted[0][6] == NOW


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [None, "false", "maybe"])
async def test_off_or_unreadable_switch_reads_and_writes_nothing(monkeypatch, value):
    inserted, calls = harness(monkeypatch, [row("O1", "L1", UUID(int=1))], {"O1": [shipment()]}, on=value)
    monkeypatch.setattr(detect, "user_connection", None)  # would fail if touched
    assert await detect.detect_posted_from_ebay(object(), USER, "req") == {"waiting": 0, "posted": 0, "unavailable": 0}
    assert not inserted and not calls


def test_wiring_and_sql_scope():
    from pathlib import Path
    posting = Path("backend/app/order_posting.py").read_text()
    assert posting.count("detect_posted_from_ebay(") == 2
    assert posting.index("detect_posted_from_ebay(pool") < posting.index("refresh_ebay_deliveries(pool")
    sql = detect.AWAITING_EBAY_POSTING_SQL
    for needed in ("o.source='EBAY'", "i.status='SOLD'", "eol.owner_id=oi.owner_id",
                   "eol.ebay_order_id=o.source_reference", "f.order_item_id is null",
                   "i.owner_id=oi.owner_id"):
        assert needed in sql
    assert "update " not in sql.lower() and "delete " not in sql.lower()
