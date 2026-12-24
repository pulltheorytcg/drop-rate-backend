"""Print label for a label bought in Shopify admin (24 Dec 2026). Reads only: nothing here can buy."""

import asyncio
from uuid import uuid4

import pytest

import app.shipping_labels as labels
from app.shopify_client import ShopifyApiError
from app.shopify_shipping_labels import read_fulfilment_label_gid
from test_shipping_labels import _configured, _fake_database, _http_error, _journal

FULFILMENT = "gid://shopify/Fulfillment/77"
LABEL = "gid://shopify/ShippingLabel/88"
ORDER, LINE = "8889", "2094"
ITEM = uuid4()


class Shopify:
    """Answers the two reads. Any purchase attempt fails the test."""

    api_version = "2026-07"

    def __init__(self, *, order=ORDER, line=LINE, label=LABEL, fulfilment=FULFILMENT, documents=None, down=False):
        self.order, self.line, self.label, self.fulfilment = order, line, label, fulfilment
        self.documents, self.down, self.asked = documents, down, []

    async def graphql(self, *, query, variables=None):
        if "shippingLabelPurchase(" in query or "mutation" in query:
            raise AssertionError("Shopify must never be asked to buy or change anything here")
        if self.down:
            raise ShopifyApiError("timed out", retryable=True)
        if "DropRateShopifyFulfilmentLabel" in query:
            self.asked.append("fulfilment")
            if self.fulfilment is None:
                return {"fulfillment": None}
            return {"fulfillment": {
                "id": self.fulfilment, "order": {"id": f"gid://shopify/Order/{self.order}"},
                "fulfillmentLineItems": {"nodes": [{"lineItem": {"id": f"gid://shopify/LineItem/{self.line}"}}]},
                "shippingLabel": {"id": self.label} if self.label else None}}
        if "DropRateShopifyShippingLabelDocuments" in query:
            self.asked.append("documents")
            return {"shippingLabel": {"id": variables["id"], "cancellable": False,
                                      "shippingDocuments": self.documents or []}}
        raise AssertionError(f"unexpected Shopify call: {query[:60]}")


def _item(**extra):
    return {"order_item_id": ITEM, "shopify_order_id": ORDER, "shopify_line_item_id": LINE, "already_posted": True,
            "posted_tracking": "YD123456789GB", "posted_fulfilment_gid": FULFILMENT, "posted_source": "SHOPIFY", **extra}


def _parcel(item=None, latest=None, problem="ALREADY_POSTED"):
    return {"latest": latest, "problem": problem, "items": [item or _item()]}


def test_only_a_card_posted_from_shopifys_own_fulfilment_counts():
    assert labels.shopify_bought(_parcel(), ITEM)["posted_fulfilment_gid"] == FULFILMENT
    # Typed in by hand, no fulfilment recorded, another line, or not posted at all: no.
    assert labels.shopify_bought(_parcel(_item(posted_source="SELLER")), ITEM) is None
    assert labels.shopify_bought(_parcel(_item(posted_fulfilment_gid=None)), ITEM) is None
    assert labels.shopify_bought(_parcel(), uuid4()) is None
    for problem in (None, "ORDER_NOT_PAID", "EBAY_ORDER", "DROP_RATE_POSTS", "ADDRESS_MISSING"):
        assert labels.shopify_bought(_parcel(problem=problem), ITEM) is None
    # The app's own bought or pending label always wins.
    for status in ("PURCHASED", "RESERVED", "SUBMITTED", "UNKNOWN"):
        if status in labels.LIVE_STATUSES:
            assert labels.shopify_bought(_parcel(latest={"status": status}), ITEM) is None


def test_the_view_offers_print_only_and_carries_no_ids():
    view = labels.shopify_bought_view(_item())
    assert view == {"state": "PRINT", "can_get": False, "can_print": True, "bought_in_shopify": True,
                    "tracking_number": "YD123456789GB"}


def test_the_label_is_found_only_for_the_exact_fulfilment_order_and_line():
    async def find(shop, fulfilment=FULFILMENT):
        return await read_fulfilment_label_gid(shop, fulfilment, order_reference=ORDER, line_reference=LINE)

    assert asyncio.run(find(Shopify())) == LABEL
    assert asyncio.run(find(Shopify(order="1"))) is None          # another order's fulfilment
    assert asyncio.run(find(Shopify(line="1"))) is None           # the fulfilment does not contain this card
    assert asyncio.run(find(Shopify(label=None))) is None         # fulfilled by hand, no label
    assert asyncio.run(find(Shopify(label="gid://shopify/Product/1"))) is None
    assert asyncio.run(find(Shopify(fulfilment=None))) is None    # Shopify no longer has it
    assert asyncio.run(find(Shopify(fulfilment="gid://shopify/Fulfillment/78"))) is None   # answered about another
    with pytest.raises(ValueError):
        asyncio.run(find(Shopify(), "gid://shopify/Order/77"))


def _wire(monkeypatch, parcel):
    _configured(monkeypatch)
    store = _fake_database(monkeypatch, _journal("FAILED"))

    async def load(connection, access, order_item_id):
        return parcel

    fetched = []

    async def fetch(link):
        fetched.append(link)
        return b"%PDF", "application/pdf"

    monkeypatch.setattr(labels, "_load_parcel", load)
    monkeypatch.setattr(labels, "fetch_document", fetch)
    return store, fetched


DOCS = [{"documentType": "LABEL", "format": "PDF", "url": "https://labels.shopifycdn.example/BUYER-NAME.pdf"}]


def test_printing_reads_the_document_and_changes_nothing(monkeypatch):
    store, fetched = _wire(monkeypatch, _parcel())
    monkeypatch.setenv("TCG_SHOPIFY_LABEL_DOCUMENT_HOSTS", "shopifycdn.example")
    before = dict(store.row)
    shop = Shopify(documents=DOCS)
    for _ in range(2):   # reprinting is the same read again
        response = asyncio.run(labels.label_document(object(), uuid4(), "req", ITEM, client=shop))
        assert response.body == b"%PDF" and response.headers["cache-control"] == "no-store, private"
    assert len(fetched) == 2 and shop.asked == ["fulfilment", "documents"] * 2
    assert dict(store.row) == before, "no label row of ours is counted or changed"
    assert "BUYER" not in response.headers["content-disposition"]


def test_printing_fails_closed(monkeypatch, caplog):
    _, fetched = _wire(monkeypatch, _parcel())

    def refused(shop):
        return _http_error(lambda: asyncio.run(labels.label_document(object(), uuid4(), "req", ITEM, client=shop)))

    # No allowed hosts: nothing fetched; the host name (never the link) is logged.
    with caplog.at_level("WARNING"):
        error = refused(Shopify(documents=DOCS))
    assert error.status_code == 503 and error.detail["code"] == "LABEL_HOSTS_NOT_SET"
    assert "labels.shopifycdn.example" in caplog.text and "BUYER-NAME" not in caplog.text
    monkeypatch.setenv("TCG_SHOPIFY_LABEL_DOCUMENT_HOSTS", "shopifycdn.example")
    # Wrong order, wrong line or no label in Shopify: a plain "no label", nothing fetched.
    for shop in (Shopify(order="1", documents=DOCS), Shopify(line="1", documents=DOCS), Shopify(label=None)):
        error = refused(shop)
        assert error.status_code == 404 and error.detail["code"] == "NO_SHOPIFY_LABEL"
    # A document on a host that is not allowed, or Shopify down: unavailable, nothing fetched.
    other = [{**DOCS[0], "url": "https://elsewhere.example/x.pdf"}]
    for shop in (Shopify(documents=other), Shopify(down=True)):
        error = refused(shop)
        assert error.status_code == 502 and error.detail["code"] == "LABEL_UNAVAILABLE"
    assert not fetched


def test_a_card_that_does_not_qualify_keeps_the_old_answer(monkeypatch):
    monkeypatch.setenv("TCG_SHOPIFY_LABEL_DOCUMENT_HOSTS", "shopifycdn.example")
    for parcel in (_parcel(_item(posted_source="SELLER")), _parcel(problem="DROP_RATE_POSTS"),
                   _parcel(problem="EBAY_ORDER")):
        _wire(monkeypatch, parcel)
        shop = Shopify(documents=DOCS)
        error = _http_error(lambda: asyncio.run(labels.label_document(object(), uuid4(), "req", ITEM, client=shop)))
        assert error.detail["code"] == "LABEL_NOT_READY" and shop.asked == []


def test_switched_off_means_refused_before_anything_is_read(monkeypatch):
    monkeypatch.delenv("TCG_SHOPIFY_LABELS_ENABLED", raising=False)
    shop = Shopify(documents=DOCS)
    error = _http_error(lambda: asyncio.run(labels.label_document(object(), uuid4(), "req", ITEM, client=shop)))
    assert error.detail["code"] == "LABELS_OFF" and shop.asked == []
