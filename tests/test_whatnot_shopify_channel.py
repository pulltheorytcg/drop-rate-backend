"""Whatnot sales through Whatnot's Shopify app: channel rule, fee entry and what stays unchanged.

The database journey (real triggers, refunds, release) is
tests/whatnot_shopify_channel_postgres.py, run in CI by shopify-order-journey.yml.
"""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app import whatnot_shopify_channel as channel

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "backend" / "app"
MIGRATION = ROOT / "database" / "migrations" / "20261204170000_whatnot_shopify_sales_channel.sql"


@pytest.mark.parametrize("payload, expected", [
    ({"source_name": "web", "app_id": 580111}, {"source_name": "web", "app_id": "580111"}),
    ({"source_name": "  whatnot  ", "app_id": "4242424242"}, {"source_name": "whatnot", "app_id": "4242424242"}),
    ({}, {"source_name": None, "app_id": None}),
    ({"source_name": "", "app_id": 0}, {"source_name": None, "app_id": None}),
    ({"source_name": "x" * 201, "app_id": -5}, {"source_name": None, "app_id": None}),
    ({"source_name": "evil\nINJECTED", "app_id": True}, {"source_name": None, "app_id": None}),
    ({"source_name": 12, "app_id": 1.5}, {"source_name": None, "app_id": None}),
    ({"source_name": ["web"], "app_id": "12ab"}, {"source_name": None, "app_id": None}),
    ({"app_id": "1" * 21}, {"source_name": None, "app_id": None}),
])
def test_origin_is_read_exactly_or_not_at_all(payload, expected):
    assert channel.order_origin(payload) == expected


def test_origin_of_a_payload_that_is_not_an_object():
    assert channel.order_origin(None) == {"source_name": None, "app_id": None}
    assert channel.order_origin(["web"]) == {"source_name": None, "app_id": None}


class Lookup:
    """A connection that answers the identifier lookup and counts queries."""

    def __init__(self, channels):
        self.channels = channels
        self.queries = []

    async def fetch(self, sql, *args):
        self.queries.append((sql, args))
        return [{"channel": c} for c in self.channels]


def detect(connection, payload, caplog):
    with caplog.at_level(logging.INFO, logger=channel.__name__):
        return asyncio.run(channel.channel_for_order(connection, payload, "123"))


def test_recognised_app_id_is_whatnot_and_logged(caplog):
    connection = Lookup(["WHATNOT"])
    found, origin = detect(connection, {"app_id": 4242424242, "source_name": "whatnot"}, caplog)
    assert found == "WHATNOT" and origin == {"source_name": "whatnot", "app_id": "4242424242"}
    assert connection.queries[0][1] == ("whatnot", "4242424242")
    assert "SHOPIFY_ORDER_ORIGIN order=123 source_name='whatnot' app_id=4242424242 channel=WHATNOT recognised=yes" \
        in caplog.text


def test_unknown_origin_is_logged_and_treated_as_shopify(caplog):
    found, _ = detect(Lookup([]), {"app_id": 777, "source_name": "some_app"}, caplog)
    assert found is None
    assert "source_name='some_app' app_id=777 channel=SHOPIFY recognised=no" in caplog.text


def test_no_origin_asks_nothing_and_is_shopify(caplog):
    connection = Lookup(["WHATNOT"])
    found, _ = detect(connection, {"name": "#1001", "tags": "whatnot", "note": "Whatnot"}, caplog)
    assert found is None and connection.queries == [], "never guessed from tags, titles or notes"
    assert "source_name=None app_id=None channel=SHOPIFY recognised=no" in caplog.text


def test_conflicting_identifiers_fail_closed_to_shopify(caplog):
    found, _ = detect(Lookup(["WHATNOT", "OTHER"]), {"app_id": 5}, caplog)
    assert found is None
    assert "SHOPIFY_ORDER_ORIGIN_CONFLICT" in caplog.text


def test_lookup_failure_rolls_the_order_back():
    class Broken:
        async def fetch(self, *_):
            raise RuntimeError("database gone")

    with pytest.raises(RuntimeError):
        asyncio.run(channel.channel_for_order(Broken(), {"app_id": 5}, "1"))


def test_rule_is_exact_identifiers_only():
    sql = " ".join(channel.CHANNEL_SQL.split())
    assert "field='source_name'" in sql and "lower(value)=lower($1::text)" in sql
    assert "field='app_id'" in sql and "value=$2::text" in sql
    assert "like" not in sql.lower() and "~" not in sql


@pytest.mark.parametrize("fee, note", [(0, "note"), (-1, "note"), (True, "note"), (1.5, "note"), (10, ""),
                                       (10, " "), (10, "x" * 301)])
def test_bad_fee_entries_are_refused_before_any_query(fee, note):
    class NoQueries:
        def __getattr__(self, name):
            raise AssertionError("no query for a refused entry")

    with pytest.raises(HTTPException) as caught:
        asyncio.run(channel.record_fee(NoQueries(), order_item_id=uuid4(), fee_minor=fee, source_note=note))
    assert caught.value.status_code == 422


def test_fee_request_is_strict():
    assert channel.FeeRequest(fee_minor=125, source_note="Whatnot earnings").fee_minor == 125
    for bad in ({"fee_minor": "125", "source_note": "x"}, {"fee_minor": 1.25, "source_note": "x"},
                {"fee_minor": 0, "source_note": "x"}, {"fee_minor": 5, "source_note": ""},
                {"fee_minor": 5, "source_note": "x", "owner_id": "someone"}):
        with pytest.raises(ValidationError):
            channel.FeeRequest(**bad)
    with pytest.raises(ValidationError):
        channel.IdentifierRequest(field="title", value="Whatnot", note="never from a title")


def test_keys_make_one_fee_and_one_reversal_per_card():
    item = uuid4()
    assert channel.fee_key(item) == f"whatnot-shopify-fee:{item}"
    assert channel.fee_reversal_key(item) == f"whatnot-shopify-fee-reversal:{item}"
    assert channel.fee_key(item) != channel.fee_key(uuid4())


def test_migration_rules_and_grants_snapshot():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert "check (sales_channel is null or (sales_channel = 'WHATNOT' and source = 'SHOPIFY'))" in sql
    assert "for insert with check (tcg.is_platform_admin() and created_by = tcg.current_user_id())" in sql
    assert "grant select, insert on tcg.sales_channel_identifiers to tcg_api;" in sql
    assert "update on tcg.sales_channel_identifiers" not in sql and "delete on tcg.sales_channel_identifiers" not in sql
    assert "'SALES_CHANNEL_IDENTIFIER_ADDED'" in sql and "security definer" in sql
    grants = json.loads((ROOT / "tests/fixtures/tcg_api_production_grants.json").read_text(encoding="utf-8"))
    assert grants["tcg.sales_channel_identifiers"] == "s i"
    assert grants["tcg.orders"] == "s i u ucol", "orders already allow the update that marks earlier orders"


def test_shopify_orders_keep_their_source_and_record_the_channel():
    pipeline = (APP / "shopify_pipeline.py").read_text(encoding="utf-8")
    assert "values($1,'SHOPIFY',$2,$3,'GBP','PAID',$4,$5,$6,$7)" in pipeline
    assert "sales_channel, origin = await channel_for_order(connection, payload, order_reference)" in pipeline
    # Refund, cancel and duplicate checks still find the order by source SHOPIFY.
    assert pipeline.count("where source='SHOPIFY' and source_reference=$1") >= 3


def test_fee_hold_and_shopify_fee_import_rules():
    from app import sale_reconciliation as rec

    sql = " ".join(rec.UNCONFIRMED_SQL.split())
    assert ("(o.source='SHOPIFY' and (select to_jsonb(sc)->>'sales_channel' from tcg.orders sc where sc.id=o.id) is null and rec.fees_reconciled_at is null)") in sql
    finance = (APP / "finance.py").read_text(encoding="utf-8")
    assert finance.count("record Whatnot's fee instead of importing Shopify fees") == 2
    release = (APP / "funds_release.py").read_text(encoding="utf-8")
    assert "rec.fees_reconciled_at is not null and rec.shipping_cost_reconciled_at is not null" in release


def test_seller_and_founder_screens_say_whatnot():
    owner = (APP / "static" / "owner-portal.js").read_text(encoding="utf-8")
    assert 'WHATNOT: "Whatnot"' in owner and '" · fee pending"' in owner and "Whatnot fee not confirmed yet" in owner
    assert "item.sales_channel || item.source" in owner
    orders = (APP / "static" / "founder-orders.js").read_text(encoding="utf-8")
    assert "Sold on Whatnot · fee pending" in orders and "/api/v1/founder/whatnot-shopify/order-items/" in orders
    founder = (APP / "static" / "founder-finance.js").read_text(encoding="utf-8")
    assert "Record Whatnot fee" in founder and 'WHATNOT: "Whatnot"' in founder


def test_admin_order_row_offers_the_fee_only_while_it_is_pending():
    from app.order_status import admin_order_row

    base = {"order_item_id": uuid4(), "owner_id": uuid4(), "seller_name": "S", "order_number": "#1",
            "order_status": "PAID", "placed_at": None, "net_sale_minor": 450, "inventory_code": "INV-1",
            "card_name": "Snorlax", "set_name": "Jungle", "card_number": "11"}
    assert admin_order_row({**base, "sales_channel": "WHATNOT", "fees_reconciled": False}, [])["can_record_whatnot_fee"]
    assert not admin_order_row({**base, "sales_channel": "WHATNOT", "fees_reconciled": True}, [])["can_record_whatnot_fee"]
    assert not admin_order_row({**base, "sales_channel": None, "fees_reconciled": False}, [])["can_record_whatnot_fee"]
    assert not admin_order_row({**base, "sales_channel": "WHATNOT", "fees_reconciled": False,
                                "order_status": "REFUNDED"}, [])["can_record_whatnot_fee"]


def test_routes_are_registered_and_founder_only():
    paths = {route.path for route in channel.router.routes}
    main = (APP / "main.py").read_text(encoding="utf-8")
    assert "app.include_router(whatnot_shopify_channel_router)" in main
    for path in ("/api/v1/founder/whatnot-shopify/identifiers", "/api/v1/founder/whatnot-shopify/recent-origins",
                 "/api/v1/founder/whatnot-shopify/order-items/{order_item_id}/fee"):
        assert path in paths, path
    source = (APP / "whatnot_shopify_channel.py").read_text(encoding="utf-8")
    assert source.count("await require_business_founder(connection)") == 4


def test_code_runs_before_the_migration_is_applied():
    """Railway can deploy before the migration: reads tolerate the missing column, orders are written as before."""

    pipeline = (APP / "shopify_pipeline.py").read_text(encoding="utf-8")
    assert "values($1,'SHOPIFY',$2,$3,'GBP','PAID',$4)\n" in pipeline, "the pre-migration insert is kept"
    assert "if await channel_ready(connection):" in pipeline
    for name in ("finance.py", "order_status.py", "owner_portal_finance.py", "sale_reconciliation.py"):
        source = (APP / name).read_text(encoding="utf-8")
        assert "o.sales_channel" not in source.replace("sc.id=o.id", ""), name
        assert channel.SALES_CHANNEL_OF_O in source, name

    class NotMigrated:
        async def fetchval(self, sql, *args):
            assert "to_regclass('tcg.sales_channel_identifiers')" in sql
            return False

    channel._ready = False
    assert asyncio.run(channel.channel_ready(NotMigrated())) is False
    with pytest.raises(HTTPException) as caught:
        asyncio.run(channel._require_ready(NotMigrated()))
    assert caught.value.status_code == 503
    assert asyncio.run(channel.reverse_fees_after_refund(type("C", (), {
        "fetchval": staticmethod(lambda *a: asyncio.sleep(0, result=None))})(), uuid4())) == []
