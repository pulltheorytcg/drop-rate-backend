"""Shopify orders from an unknown app or a test app are held, never silently treated as shop sales.

The database journey (real alerts, fee import, release) is step 13 of
tests/whatnot_shopify_channel_postgres.py.
"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app import channel_alerts
from app import whatnot_shopify_channel as channel

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "backend" / "app"
UNKNOWN = channel_alerts.SHOPIFY_ORDER_ORIGIN_UNKNOWN
TEST = channel_alerts.SHOPIFY_TEST_ORDER
CONNECTOR = "341262598145"


def origin(app_id=None, source_name=None):
    return {"source_name": source_name, "app_id": app_id}


@pytest.mark.parametrize("found, channel_name, test, expected", [
    (origin("580111", "web"), None, False, None),               # the Drop Rate shop
    (origin(None, "web"), None, False, None),                   # no app named: ordinary, as before
    (origin(None, None), None, False, None),
    (origin("4242424242", "whatnot"), "WHATNOT", False, None),  # a known channel
    (origin("999888777", "some_app"), None, False, UNKNOWN),
    (origin("999888777", None), None, False, UNKNOWN),
    (origin(CONNECTOR, CONNECTOR), None, False, TEST),           # Shopify Claude Connector App
    (origin(CONNECTOR, CONNECTOR), "WHATNOT", False, TEST),      # never a real sale, whatever the table says
    (origin("580111", "web"), None, True, TEST),                 # Shopify marked the order test
])
def test_which_orders_are_held(found, channel_name, test, expected):
    assert channel.origin_hold_code(found, channel_name, test=test) == expected


def test_known_apps_are_exact():
    assert channel.ONLINE_STORE_APP_ID == "580111" and channel.ONLINE_STORE_SOURCE_NAME == "web"
    assert channel.TEST_APP_IDS == {CONNECTOR: "Shopify Claude Connector App"}


def test_holds_stop_release_and_payouts():
    assert set(channel_alerts.ORIGIN_HOLD_CODES) == {UNKNOWN, TEST}
    assert set(channel_alerts.ORIGIN_HOLD_CODES) < set(channel_alerts.ORDER_HOLD_CODES)
    assert set(channel_alerts.EBAY_REFUND_HOLD_CODES + channel_alerts.WHATNOT_HOLD_CODES) < set(
        channel_alerts.ORDER_HOLD_CODES)
    for code in channel_alerts.ORIGIN_HOLD_CODES:
        severity, title, detail, action = channel_alerts._ALERTS[code]
        assert severity == "HIGH" and "{reference}" in title and "held" in detail
    assert "cancel the order in shopify admin with restock" in channel_alerts._ALERTS[TEST][3].lower()
    release = (APP / "funds_release.py").read_text(encoding="utf-8")
    assert "list(ORDER_HOLD_CODES)" in release


class Savepoint:
    def __init__(self, fail):
        self.fail = fail

    async def __aenter__(self):
        if self.fail:
            raise RuntimeError("savepoint refused")

    async def __aexit__(self, *exc):
        return False


class AlertConnection:
    """Answers the admin-owner lookup and records the Action Required upsert."""

    def __init__(self, *, fail=False, status=None):
        self.fail = fail
        self.status = status
        self.upserts = []
        self.asked = []

    def transaction(self):
        return Savepoint(self.fail)

    async def fetchval(self, sql, *args):
        self.asked.append((sql, args))
        if "from tcg.owner_memberships" in sql:
            return uuid4()
        if "from tcg.action_required_items" in sql:
            return self.status
        raise AssertionError(sql)

    async def fetchrow(self, sql, *args):
        assert "insert into tcg.action_required_items" in sql
        self.upserts.append(args)
        return {"id": uuid4()}


def test_the_hold_is_written_with_the_order_and_logged_at_warning(caplog):
    connection = AlertConnection()
    order_id = uuid4()
    with caplog.at_level(logging.WARNING, logger=channel.__name__):
        written = asyncio.run(channel.hold_order_origin(
            connection, code=TEST, order_id=order_id, order_reference="6100000000001", order_number="#1006",
            origin=origin(CONNECTOR, CONNECTOR)))
    assert written is True and len(connection.upserts) == 1
    args = connection.upserts[0]
    assert TEST in args and "shopify_test_order:6100000000001" in args
    metadata = next(a for a in args if isinstance(a, str) and a.startswith("{"))
    assert f'"order_id": "{order_id}"' in metadata and "Shopify Claude Connector App" in metadata
    assert "SHOPIFY_ORDER_ORIGIN_HELD order=6100000000001 source_name='341262598145' app_id=341262598145 " \
           "code=SHOPIFY_TEST_ORDER" in caplog.text


def test_a_failed_hold_never_stops_the_sale_being_recorded(caplog):
    with caplog.at_level(logging.ERROR, logger=channel.__name__):
        written = asyncio.run(channel.hold_order_origin(
            AlertConnection(fail=True), code=UNKNOWN, order_id=uuid4(), order_reference="7", order_number=None,
            origin=origin("999888777")))
    assert written is False
    assert "SHOPIFY_ORDER_ORIGIN_HOLD_NOT_RAISED order=7 code=SHOPIFY_ORDER_ORIGIN_UNKNOWN" in caplog.text


def state(connection, **kwargs):
    base = {"order_id": uuid4(), "order_reference": "8", "order_number": "#8", "source_name": None, "app_id": None}
    return asyncio.run(channel.origin_hold_state(connection, **{**base, **kwargs}))


def test_fee_import_opens_a_missing_hold_and_respects_the_founder():
    missing = AlertConnection(status=None)
    assert state(missing, app_id="999888777") == "HELD" and len(missing.upserts) == 1
    assert state(AlertConnection(status=None), app_id=CONNECTOR) == "HELD"
    opened = AlertConnection(status="OPEN")
    assert state(opened, app_id="999888777") == "HELD" and opened.upserts == []
    for closed in ("RESOLVED", "DISMISSED"):
        connection = AlertConnection(status=closed)
        assert state(connection, app_id="999888777") == "CLEAR" and connection.upserts == [], "never reopened"
    for shop in ({"app_id": "580111", "source_name": "web"}, {"app_id": None, "source_name": None},
                 {"app_id": None, "source_name": "web"}):
        connection = AlertConnection()
        assert state(connection, **shop) == "CLEAR" and connection.asked == []


@pytest.mark.parametrize("field, value", [
    ("app_id", "580111"), ("app_id", CONNECTOR), ("source_name", "web"), ("source_name", "WEB"),
    ("source_name", CONNECTOR),
])
def test_the_shop_and_test_apps_cannot_be_added_as_whatnot(field, value):
    class Untouched:
        async def fetchrow(self, *args):
            raise AssertionError("refused before any query")

    with pytest.raises(HTTPException) as refused:
        asyncio.run(channel.add_identifier(Untouched(), field=field, value=value, note="wrong"))
    assert refused.value.status_code == 422


def test_wiring_in_the_webhook_fee_import_and_manual_import():
    pipeline = (APP / "shopify_pipeline.py").read_text(encoding="utf-8")
    insert = pipeline.index("sales_channel,origin_source_name,origin_app_id)")
    hold = pipeline.index('hold_code = origin_hold_code(origin, sales_channel, test=payload.get("test") is True)')
    assert insert < hold < pipeline.index("await hold_order_origin(connection, code=hold_code")
    reconcile = (APP / "sale_reconciliation.py").read_text(encoding="utf-8")
    assert reconcile.index("state = await origin_hold_state(") < reconcile.index("await _reconcile_shopify_fees_once(")
    assert 'counts["fees_held"] += 1' in reconcile
    finance = (APP / "finance.py").read_text(encoding="utf-8")
    assert "if await order_origin_held(connection, order[\"id\"]):" in finance
    source = (APP / "whatnot_shopify_channel.py").read_text(encoding="utf-8")
    assert "resolve_channel_alert_in_transaction(\n                connection, SHOPIFY_ORDER_ORIGIN_UNKNOWN" in source
