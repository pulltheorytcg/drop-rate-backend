"""Untracked orders: telling Shopify a line was posted so the buyer gets the dispatch email (30 Dec 2026)."""
import asyncio

import pytest

from app import untracked_dispatch as ud
from app.shopify_client import ShopifyApiError

ORDER = "gid://shopify/Order/1001"
LINE = "gid://shopify/LineItem/2002"
FO = "gid://shopify/FulfillmentOrder/3003"
FO_LINE = "gid://shopify/FulfillmentOrderLineItem/4004"
DONE = "gid://shopify/Fulfillment/5005"


def _order(remaining=1, status="OPEN", line=LINE, extra=()):
    return {"id": ORDER, "fulfillmentOrders": {"nodes": [
        {"id": FO, "status": status, "lineItems": {"nodes": [
            {"id": FO_LINE, "remainingQuantity": remaining, "lineItem": {"id": line}}, *extra]}}]}}


class Client:
    def __init__(self, order, *, errors=None, fail_read=None, fail_write=None, gid=DONE):
        self.order, self.errors, self.fail_read, self.fail_write, self.gid = order, errors, fail_read, fail_write, gid
        self.writes = []

    async def graphql(self, *, query, variables=None):
        if "fulfillmentCreate" in query:
            if self.fail_write:
                raise self.fail_write
            self.writes.append(variables)
            # Shopify now holds the line as sent: a second read finds nothing open.
            self.order = _order(remaining=0, status="CLOSED")
            return {"fulfillmentCreate": {"fulfillment": {"id": self.gid} if self.gid else None,
                                          "userErrors": self.errors or []}}
        if self.fail_read:
            raise self.fail_read
        assert variables == {"id": ORDER}
        return {"order": self.order}


def _send(client, order="1001", line="2002"):       # the stored references are the numeric ids
    return asyncio.run(ud.mark_sent(client, order, line))


def test_marks_exactly_the_sold_line_and_tells_the_buyer():
    other = {"id": "gid://shopify/FulfillmentOrderLineItem/9", "remainingQuantity": 1,
             "lineItem": {"id": "gid://shopify/LineItem/77"}}
    client = Client(_order(extra=(other,)))
    assert _send(client) == {"state": "SENT", "shopify_fulfillment_gid": DONE}
    assert client.writes == [{"fulfillment": {
        "notifyCustomer": True, "trackingInfo": {"company": "Royal Mail"},
        "lineItemsByFulfillmentOrder": [{"fulfillmentOrderId": FO,
                                         "fulfillmentOrderLineItems": [{"id": FO_LINE, "quantity": 1}]}]}}]
    assert "number" not in client.writes[0]["fulfillment"]["trackingInfo"]     # no tracking number is invented


def test_a_retry_writes_nothing_once_shopify_holds_it():
    client = Client(_order())
    assert _send(client)["state"] == "SENT"
    assert _send(client) == {"state": "NOTHING_OPEN", "shopify_fulfillment_gid": None}
    assert len(client.writes) == 1


@pytest.mark.parametrize("order,state", [
    (_order(remaining=0), "NOTHING_OPEN"),
    (_order(status="CLOSED"), "NOTHING_OPEN"),
    (_order(status="CANCELLED"), "NOTHING_OPEN"),
    (_order(line="gid://shopify/LineItem/other"), "NOTHING_OPEN"),       # wrong line: never fulfil a neighbour
    (_order(remaining=2), "AMBIGUOUS"),
    (_order(extra=({"id": "gid://shopify/FulfillmentOrderLineItem/8", "remainingQuantity": 1,
                    "lineItem": {"id": LINE}},)), "AMBIGUOUS"),
    (_order(remaining=None), "UNREADABLE"), (_order(remaining="1"), "UNREADABLE"), (_order(remaining=True), "UNREADABLE"),
    (_order(remaining=-1), "UNREADABLE"),
    (None, "UNREADABLE"), ("text", "UNREADABLE"),
])
def test_anything_unclear_is_left_alone(order, state):
    client = Client(order)
    assert _send(client) == {"state": state, "shopify_fulfillment_gid": None}
    assert client.writes == []


def test_malformed_ids_from_shopify_are_not_sent_back():
    broken = _order()
    broken["fulfillmentOrders"]["nodes"][0]["id"] = "not-a-gid"
    client = Client(broken)
    assert _send(client)["state"] == "UNREADABLE" and client.writes == []


@pytest.mark.parametrize("kwargs,state", [
    ({"errors": [{"field": ["fulfillment"], "message": "no"}]}, "REFUSED"),
    ({"gid": None}, "REFUSED"), ({"gid": "gid://shopify/Order/1"}, "REFUSED"),
])
def test_a_refusal_is_reported_not_raised(kwargs, state):
    assert _send(Client(_order(), **kwargs)) == {"state": state, "shopify_fulfillment_gid": None}


@pytest.mark.parametrize("kwargs", [
    {"fail_read": ShopifyApiError("away")}, {"fail_write": ShopifyApiError("away")},
])
def test_shopify_being_away_never_raises(kwargs, caplog):
    with caplog.at_level("WARNING"):
        assert _send(Client(_order(), **kwargs)) == {"state": "UNAVAILABLE", "shopify_fulfillment_gid": None}
    assert "UNTRACKED_DISPATCH_UNAVAILABLE" in caplog.text


def test_no_client_or_a_bad_reference_does_nothing():
    assert _send(None)["state"] == "UNAVAILABLE"
    client = Client(_order())
    for order, line in ((None, "2002"), ("1001", None), ("nonsense", "2002"), ("1001", "nonsense"), (ORDER, LINE)):
        assert _send(client, order, line)["state"] == "UNAVAILABLE"
    assert client.writes == []


# --- wired into the posting step ------------------------------------------------------------
from tests.test_untracked_postage import SWITCH, _post, db, store  # noqa: E402,F401
from app import order_posting as op  # noqa: E402


@pytest.mark.asyncio
async def test_posting_untracked_tells_shopify_once_and_a_retry_tries_again_only_until_held(db, store, monkeypatch):  # noqa: F811
    monkeypatch.setenv(SWITCH, "true")
    calls = []

    async def mark(client, order_reference, line_reference):
        calls.append((order_reference, line_reference))
        return {"state": "UNAVAILABLE", "shopify_fulfillment_gid": None}
    monkeypatch.setattr(ud, "mark_sent", mark)
    monkeypatch.setattr(op, "_client", lambda: object())
    first = await _post()
    assert first["state"] == "POSTED" and first["shopify_dispatch"] == "UNAVAILABLE"
    assert db["row"]["carrier"] == op.SERVICE_LABELS[op.UNTRACKED]        # the record stands
    again = await _post()
    assert again["state"] == "ALREADY_POSTED" and len(calls) == 2         # tried again, nothing re-recorded


@pytest.mark.asyncio
async def test_a_crash_in_the_shopify_step_never_undoes_the_posting(db, store, monkeypatch):  # noqa: F811
    monkeypatch.setenv(SWITCH, "true")

    async def boom(*args):
        raise RuntimeError("unexpected")
    monkeypatch.setattr(ud, "mark_sent", boom)
    monkeypatch.setattr(op, "_client", lambda: object())
    result = await _post()
    assert result["state"] == "POSTED" and result["shopify_dispatch"] == "UNAVAILABLE"
    assert db["row"] is not None


@pytest.mark.asyncio
async def test_tracked_and_switched_off_orders_never_reach_the_shopify_step(db, store, monkeypatch):  # noqa: F811
    async def never(*args):
        raise AssertionError("must not be called")
    monkeypatch.setattr(ud, "mark_sent", never)
    assert "shopify_dispatch" not in await _post()                         # switch off
    monkeypatch.setenv(SWITCH, "true")
    db["row"] = None
    assert "shopify_dispatch" not in await _post(tracking_number="CD123456789GB")
