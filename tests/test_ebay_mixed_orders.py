"""An eBay order holding Drop Rate cards and items listed on eBay by hand.

The full journey (sale, Shopify, ledger, alerts) runs on PostgreSQL in
tests/cross_channel_sync_postgres.py (8) and tests/ebay_refunds_postgres.py (R15).
"""
from __future__ import annotations

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import asyncpg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import ebay_sales
from app.ebay_fees import recorded_fee_share
from app.ebay_refunds import EbayRefunds, Line, plan_ebay_refunds


def gbp(value: str) -> dict:
    return {"value": value, "currency": "GBP"}


def item(line_id, listing, price, *, quantity=1, sku=None):
    return {"lineItemId": line_id, "legacyItemId": listing, "quantity": quantity, "sku": sku,
            "title": f"Card {line_id}", "lineItemCost": gbp(price)}


def order(*items):
    return {"orderId": "27-1", "creationDate": "2026-12-31T12:00:00Z",
            "pricingSummary": {"deliveryCost": gbp("2.90")}, "lineItems": list(items)}


OURS = item("a", "listing-a", "6.00", sku="INV-1")
BY_HAND = item("b", "by-hand", "12.00", quantity=2, sku="DR-1")


class Pool:
    def __init__(self, links, recorded=None):
        self.conn = SimpleNamespace(
            fetch=AsyncMock(return_value=links), fetchval=AsyncMock(return_value=recorded),
            fetchrow=AsyncMock(return_value=None), execute=AsyncMock())

    @asynccontextmanager
    async def acquire(self):
        yield self.conn


LINKS = [{"listing_id": "listing-a", "sku": "INV-1"}]
RECORDED = {"action": "EBAY_ORDER_RECORDED", "order_id": str(uuid4()), "inventory_ids": ["one"]}


@pytest.fixture(autouse=True)
def shared_store(monkeypatch):
    monkeypatch.setattr(ebay_sales, "get_settings", lambda: SimpleNamespace(
        ebay_shared_store_owner_id=str(uuid4()), ebay_client_id="c", ebay_client_secret="s"))


@pytest.mark.asyncio
async def test_only_drop_rates_card_is_recorded_with_its_own_share_of_the_postage():
    pool = Pool(LINKS, RECORDED)
    result = await ebay_sales._record_ebay_order(pool, order(BY_HAND, OURS))
    sent = json.loads(pool.conn.fetchval.call_args.args[3])
    assert [(line["line_item_id"], line["sale_price_minor"], line["shipping_minor"]) for line in sent] == [
        ("a", 600, 96)]
    assert result["inventory_ids"] == ["one"]
    assert [(line["line_item_id"], line["quantity"], line["sku"]) for line in result["unmanaged_lines"]] == [
        ("b", 2, "DR-1")]


@pytest.mark.asyncio
async def test_an_order_with_nothing_of_drop_rates_records_nothing():
    pool = Pool([])
    result = await ebay_sales._record_ebay_order(pool, order(BY_HAND))
    assert (result["action"], result["order_id"], result["inventory_ids"]) == ("UNMANAGED_ORDER", None, [])
    pool.conn.fetchval.assert_not_awaited()


@pytest.mark.asyncio
async def test_more_than_one_of_a_single_physical_card_is_still_refused():
    pool = Pool(LINKS, RECORDED)
    with pytest.raises(ValueError, match="one physical unit"):
        await ebay_sales._record_ebay_order(pool, order(item("a", "listing-a", "12.00", quantity=2), BY_HAND))
    pool.conn.fetchval.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_drop_rate_sku_under_an_unknown_listing_number_is_not_treated_as_by_hand():
    # The listing number was not saved yet, or belongs to an earlier listing: the
    # database function refuses it, so eBay sends it again and the founder is told.
    pool = Pool([{"listing_id": None, "sku": "INV-1"}], RECORDED)
    result = await ebay_sales._record_ebay_order(pool, order(item("a", "not-saved", "6.00", sku="INV-1")))
    assert "unmanaged_lines" not in result
    pool.conn.fetchval.assert_awaited_once()


def post(monkeypatch, pool, ebay_order):
    raised = []

    async def alert(pool_, code, reference, **kwargs):
        raised.append((code, reference, kwargs))
        return True

    client = SimpleNamespace(get_public_key=AsyncMock(return_value={}), get_order=AsyncMock(return_value=ebay_order))
    monkeypatch.setattr(ebay_sales, "_notification_callback_settings", lambda settings: ("t", "e"))
    monkeypatch.setattr(ebay_sales, "seller_client", AsyncMock(return_value=(client, None)))
    monkeypatch.setattr(ebay_sales, "_decode_signature_header", lambda value: ("kid", b""))
    monkeypatch.setattr(ebay_sales, "verify_ebay_notification_signature", lambda *args: True)
    monkeypatch.setattr(ebay_sales, "raise_channel_alert", alert)
    zero = AsyncMock()
    monkeypatch.setattr(ebay_sales, "_zero_shopify_for_ebay_sale", zero)
    for name in ("record_fee_after_notification", "record_refunds_after_notification"):
        monkeypatch.setattr(ebay_sales, name, AsyncMock())
    monkeypatch.setattr("app.whatnot_sales.withdraw_whatnot_after_sale_elsewhere", AsyncMock())
    app = FastAPI()
    app.include_router(ebay_sales.router)
    app.state.db_pool = pool
    response = TestClient(app).post("/api/v1/ebay/order-notifications", headers={"X-EBAY-SIGNATURE": "x"}, json={
        "metadata": {"topic": "ORDER_CONFIRMATION"},
        "notification": {"notificationId": "n-1", "data": {"order": {"orderId": "27-1"}}}})
    return response, raised, zero


def test_the_card_leaves_shopify_and_the_founder_is_told_about_the_rest(monkeypatch):
    response, raised, zero = post(monkeypatch, Pool(LINKS, RECORDED), order(OURS, BY_HAND))
    assert response.status_code == 204, response.text
    assert zero.await_args.args[1] == ["one"]
    [(code, reference, kwargs)] = raised
    assert (code, reference) == ("EBAY_UNMANAGED_ORDER_LINES", "27-1")
    assert "2 x Card b (SKU DR-1)" in kwargs["extra_detail"]
    assert kwargs["metadata"]["whole_order"] is False


def test_an_ordinary_order_raises_no_alert(monkeypatch):
    response, raised, _ = post(monkeypatch, Pool(LINKS, RECORDED), order(OURS))
    assert response.status_code == 204 and raised == []


def test_a_database_refusal_is_marked_failed_alerted_and_not_quoted_to_ebay(monkeypatch):
    pool = Pool(LINKS, RECORDED)
    pool.conn.fetchval = AsyncMock(side_effect=asyncpg.CheckViolationError("internal words"))
    response, raised, _ = post(monkeypatch, pool, order(OURS))
    assert response.status_code == 502 and "internal words" not in response.text
    assert [code for code, _, _ in raised] == ["EBAY_ORDER_NOT_RECORDED"]
    assert any("status='FAILED'" in call.args[0] for call in pool.conn.execute.await_args_list)


# --- Money: only the recorded card's part ------------------------------------------------

def test_the_fee_share_is_by_price_and_whole_when_every_line_is_recorded():
    mixed = order(OURS, BY_HAND)
    assert recorded_fee_share(300, mixed, {"a"}) == 100
    assert recorded_fee_share(300, mixed, {"b"}) == 200
    assert recorded_fee_share(300, mixed, {"a", "b"}) == 300


@pytest.mark.parametrize("broken", [
    {}, None, {"lineItems": []},
    {"lineItems": [{"lineItemId": "other", "lineItemCost": gbp("1.00")}]},
    {"lineItems": [OURS, {"lineItemId": "b"}]},
    {"lineItems": [OURS, {**BY_HAND, "lineItemCost": {"value": "1.00", "currency": "USD"}}]},
    {"lineItems": [OURS, {**BY_HAND, "lineItemId": "a"}]},
])
def test_no_fee_share_is_guessed_from_an_order_that_cannot_be_read(broken):
    assert recorded_fee_share(300, broken, {"a"}) is None


def plan(refunds, recorded=None):
    line = Line(uuid4(), "a", 600, 97)
    return line, plan_ebay_refunds("27-1", [line], refunds, {line.order_item_id: recorded or 0})


BOTH = frozenset({"a", "b"})


def test_a_refund_on_the_by_hand_item_is_not_taken_from_the_card():
    for order_total in (0, 1200):  # eBay may or may not repeat it at order level
        _, result = plan(EbayRefunds("PARTIAL", False, order_total, {"b": 1200}, line_ids=BOTH))
        assert result.writes == [] and result.hold_reason is None


def test_refunds_on_both_items_record_only_the_cards():
    _, result = plan(EbayRefunds("PARTIAL", False, 1300, {"a": 100, "b": 1200}, line_ids=BOTH))
    assert [(w.item_minor, w.shipping_minor) for w in result.writes] == [(100, 0)] and result.hold_reason is None


def test_an_unplaced_refund_is_held_not_given_to_the_only_recorded_card():
    _, result = plan(EbayRefunds("PARTIAL", False, 200, line_ids=BOTH))
    assert result.writes == [] and result.may_be_elsewhere and "dismiss" in result.hold_reason
    _, alone = plan(EbayRefunds("PARTIAL", False, 200, line_ids=frozenset({"a"})))
    assert [w.item_minor for w in alone.writes] == [200] and not alone.may_be_elsewhere


def test_more_recorded_than_ebay_shows_for_the_card_is_still_held():
    _, result = plan(EbayRefunds("PARTIAL", False, 0, {"b": 1200}, line_ids=BOTH), recorded=50)
    assert result.writes == [] and "more refund" in result.hold_reason and not result.may_be_elsewhere


# Seller discounts (multi-buy, coupon, sale). eBay keeps lineItemCost and
# deliveryCost at the price before the discount and gives the reduction beside it.

def discounted(line, paid):
    return {**line, "discountedLineItemCost": gbp(paid)}


async def recorded_lines(ebay_order):
    pool = Pool(LINKS, RECORDED)
    await ebay_sales._record_ebay_order(pool, ebay_order)
    return [(line["sale_price_minor"], line["shipping_minor"])
            for line in json.loads(pool.conn.fetchval.call_args.args[3])]


@pytest.mark.asyncio
async def test_a_discounted_card_is_recorded_at_what_the_buyer_paid():
    assert await recorded_lines(order(discounted(OURS, "4.80"))) == [(480, 290)]


@pytest.mark.asyncio
async def test_postage_is_shared_by_the_price_paid():
    # 4.80 of 14.40 is a third of the postage; before the discount it was 6.00 of 15.60.
    assert await recorded_lines(order(discounted(OURS, "4.80"), discounted(BY_HAND, "9.60"))) == [(480, 97)]


@pytest.mark.asyncio
@pytest.mark.parametrize("empty", [None, {}, {"value": None, "currency": "GBP"}, {"value": "", "currency": "GBP"}])
async def test_an_order_without_a_discount_is_recorded_as_before(empty):
    line = {**OURS, "discountedLineItemCost": empty}
    assert await recorded_lines(order(line)) == await recorded_lines(order(OURS)) == [(600, 290)]


@pytest.mark.asyncio
async def test_a_discounted_price_not_in_pounds_is_refused():
    line = {**OURS, "discountedLineItemCost": {"value": "4.80", "currency": "USD"}}
    with pytest.raises(ValueError, match="GBP"):
        await recorded_lines(order(line))


@pytest.mark.asyncio
@pytest.mark.parametrize("discount,postage", [("-1.00", 190), ("1.00", 190), ("-2.90", 0), ("-5.00", 0), (None, 290)])
async def test_a_postage_discount_is_taken_off(discount, postage):
    ebay_order = order(OURS)
    ebay_order["pricingSummary"]["deliveryDiscount"] = {"value": discount, "currency": "GBP"}
    assert await recorded_lines(ebay_order) == [(600, postage)]


def test_ebays_fee_is_shared_by_the_price_paid():
    lines = order(discounted(OURS, "4.80"), discounted(BY_HAND, "9.60"))
    assert recorded_fee_share(300, lines, {"a"}) == 100
    # Only the by-hand item was discounted: the card then carries more of the fee.
    assert recorded_fee_share(300, order(OURS, discounted(BY_HAND, "6.00")), {"a"}) == 150
