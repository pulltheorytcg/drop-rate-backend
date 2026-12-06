"""Shopify-synced Whatnot Auctions made buy-it-now through the Seller API (founder tool, 6 Dec 2026)."""
import asyncio
import contextlib
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app import whatnot_synced_buy_it_now as wn
from app.whatnot_client import WhatnotApiError

LIVE = {"INV-A", "INV-B", "DRP-C"}


def variant(sku, amount="2.00", stock=1):
    return {"id": "1", "sku": sku, "price": {"amount": amount, "currency": "GBP"} if amount else None,
            "inventory": {"available_quantity": stock}}


def merch(kind="auction", reserved=True):
    return {"transaction_type": kind, "reserved_for_live": reserved}


def test_only_a_synced_auction_with_price_and_stock_is_ready():
    assert wn.judge([variant("INV-A")], merch(), LIVE)["state"] == wn.READY
    assert wn.judge([variant("DR-123")], None, LIVE)["state"] == wn.NOT_OURS  # Whatnot-only listing
    assert wn.judge([variant("INV-A"), variant("INV-B")], None, LIVE)["state"] == wn.NOT_OURS
    # Hand-made duplicates were buy-it-now: never re-activated by this tool.
    assert wn.judge([variant("INV-A")], merch("buy_it_now", True), LIVE)["state"] == "NOT_AN_AUCTION"
    assert wn.judge([variant("INV-A")], merch("buy_it_now", False), LIVE)["state"] == wn.ALREADY_BUY_IT_NOW
    assert wn.judge([variant("INV-A", amount=None)], merch(), LIVE)["state"] == "NO_PRICE"
    assert wn.judge([variant("INV-A", stock=0)], merch(), LIVE)["state"] == "NO_STOCK"
    ready = wn.judge([variant("INV-A")], merch(), LIVE)
    assert (ready["sku"], ready["price"], ready["stock"]) == ("INV-A", "2.00 GBP", 1)


class Client:
    def __init__(self, products, refuse=None, after=None):
        self.products, self.refuse, self.after, self.posted = products, refuse, after, []

    async def list_variants(self, pid):
        return [variant(self.products[pid]["sku"])]

    async def get_merchandising(self, pid):
        if pid in self.posted:
            return self.after or merch("buy_it_now", False)
        return merch(self.products[pid]["kind"], True)

    async def sell_on_profile_shop(self, pid):
        if pid == self.refuse:
            raise WhatnotApiError("WHATNOT_REQUEST_REJECTED", status_code=422, problem_type="field-not-editable",
                                  detail="changes a field that can't be edited for this product")
        self.posted.append(pid)
        return {}

    async def list_products_page(self, cursor=None):
        return {"data": [{"id": pid, "title": f"Card {pid}"} for pid in self.products], "next_cursor": None}


def run(monkeypatch, client, call):
    @contextlib.asynccontextmanager
    async def user_connection(*args, **kwargs):
        yield SimpleNamespace(fetch=fetch)

    async def fetch(sql):
        assert sql is wn.LIVE_SKUS_SQL
        return [{"sku": s} for s in LIVE]

    async def admin(_):
        return None

    monkeypatch.setattr(wn, "user_connection", user_connection)
    monkeypatch.setattr(wn, "require_platform_admin", admin)
    monkeypatch.setattr(wn, "_client", lambda: client)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=None)), state=SimpleNamespace(request_id="r"))
    return asyncio.run(call(request, SimpleNamespace(user_id="u")))


PRODUCTS = {"11": {"sku": "INV-A", "kind": "auction"}, "12": {"sku": "DR-9", "kind": "buy_it_now"},
            "13": {"sku": "INV-B", "kind": "buy_it_now"}, "14": {"sku": "DRP-C", "kind": "auction"}}


def test_scan_reads_only_and_judges_each_product(monkeypatch):
    client = Client(PRODUCTS)
    result = run(monkeypatch, client, lambda req, user: wn.scan(req, user, cursor=None))
    states = {row["product_id"]: row["state"] for row in result["rows"]}
    assert states == {"11": "READY", "12": wn.NOT_OURS, "13": "NOT_AN_AUCTION", "14": "READY"}
    assert client.posted == [] and result["next_cursor"] is None and result["mode"] == "READ_ONLY"


def test_apply_changes_each_ready_product_and_reads_it_back(monkeypatch):
    client = Client(PRODUCTS)
    payload = wn.ApplyRequest(confirm="MAKE_BUY_IT_NOW", product_ids=["11", "13", "14"])
    result = run(monkeypatch, client, lambda req, user: wn.apply(payload, req, user))
    assert [(r["product_id"], r["status"]) for r in result["results"]] == [
        ("11", "BUY_IT_NOW_LIVE"), ("13", "SKIPPED"), ("14", "BUY_IT_NOW_LIVE")]
    assert client.posted == ["11", "14"] and result["stopped"] is False


def test_apply_stops_at_the_first_refusal_and_names_it(monkeypatch):
    client = Client(PRODUCTS, refuse="11")
    payload = wn.ApplyRequest(confirm="MAKE_BUY_IT_NOW", product_ids=["11", "14"])
    result = run(monkeypatch, client, lambda req, user: wn.apply(payload, req, user))
    assert result["stopped"] is True and client.posted == []
    [stopped] = result["results"]
    assert (stopped["status"], stopped["status_code"], stopped["problem_type"]) == ("STOPPED", 422, "field-not-editable")


def test_apply_stops_when_the_read_back_is_not_live(monkeypatch):
    client = Client(PRODUCTS, after=merch("buy_it_now", True))
    payload = wn.ApplyRequest(confirm="MAKE_BUY_IT_NOW", product_ids=["11", "14"])
    result = run(monkeypatch, client, lambda req, user: wn.apply(payload, req, user))
    assert result["stopped"] is True and result["results"][0]["reason"] == "NOT_BUY_IT_NOW_AFTER_CALL"
    assert client.posted == ["11"]


def test_apply_needs_the_confirm_word_and_at_most_25_ids():
    with pytest.raises(ValidationError):
        wn.ApplyRequest(confirm="YES", product_ids=["1"])
    with pytest.raises(ValidationError):
        wn.ApplyRequest(confirm="MAKE_BUY_IT_NOW", product_ids=[str(i) for i in range(26)])
    assert any("require_platform_admin_request" in str(d.dependency) for d in wn.router.dependencies)


def test_a_missing_token_is_a_clear_503(monkeypatch):
    def missing(_settings):
        raise WhatnotApiError("WHATNOT_NOT_CONFIGURED")
    monkeypatch.setattr(wn, "whatnot_client", missing)
    monkeypatch.setattr(wn, "get_settings", lambda: SimpleNamespace())
    with pytest.raises(HTTPException) as refused:
        wn._client()
    assert refused.value.status_code == 503 and "TCG_WHATNOT_API_TOKEN" in refused.value.detail


# --- Whatnot's real id format (6 Dec 2026: a live variant id failed the documented decimal pattern) ---

def test_real_whatnot_ids_are_accepted_and_put_in_a_path_encoded():
    from app.whatnot_client import path_id, whatnot_id
    for value in ("12345", "UHJvZHVjdFZhcmlhbnROb2RlOjEyMzQ1Njc4OTAxMjM0NTY3ODk=", "a1b2_c3-d4", "Node:123/x+y"):
        assert whatnot_id(value, "variant id") == value
    assert path_id("Node:123/x+y=", "product id") == "Node%3A123%2Fx%2By%3D"
    for bad in ("", "has space", "../../etc", "x" * 201, None, True, 1.5):
        with pytest.raises(WhatnotApiError):
            whatnot_id(bad, "variant id")


def test_an_invalid_id_is_described_by_its_shape_never_its_value():
    from app.whatnot_client import decimal_id, whatnot_id
    secret = "abc DEF 123!"
    with pytest.raises(WhatnotApiError) as failed:
        whatnot_id(secret, "variant id")
    assert secret not in failed.value.detail and "abc" not in failed.value.detail
    assert "12 chars" in failed.value.detail and "digits+lower+upper" in failed.value.detail
    with pytest.raises(WhatnotApiError) as decimal:
        decimal_id("UHJvZHVjdA==", "variant id")
    assert "UHJvZHVjdA" not in decimal.value.detail and "12 chars" in decimal.value.detail


def test_list_variants_accepts_a_base64_variant_id():
    from app.whatnot_client import WhatnotClient

    class Fake(WhatnotClient):
        async def _pages(self, path, *, max_pages, reverse=None):
            assert path == "/products/UHJvZA%3D%3D/variants"
            return [{"id": "VmFyaWFudDoxMjM0NTY3ODkwMTIzNDU2Nzg5MDE=", "sku": "INV-A"}], True

    rows = asyncio.run(Fake(api_token="t").list_variants("UHJvZA=="))
    assert rows[0]["sku"] == "INV-A"


def test_stored_whatnot_ids_accept_the_same_safe_set_as_the_client():
    import re as _re
    from app.whatnot_client import _WHATNOT_ID_RE
    root = __import__("pathlib").Path(__file__).resolve().parents[1]
    sql = (root / "database/migrations/20261206140000_whatnot_id_format.sql").read_text(encoding="utf-8")
    patterns = {line.split("~ '", 1)[1].split("'", 1)[0] for line in sql.splitlines()
                if line.startswith("  check (")}
    assert patterns == {_WHATNOT_ID_RE.pattern}
    for constraint in ("whatnot_inventory_links_whatnot_product_id_check", "whatnot_inventory_links_whatnot_variant_id_check",
                       "whatnot_order_item_links_whatnot_order_id_check", "whatnot_order_item_links_whatnot_order_item_id_check",
                       "whatnot_order_item_links_whatnot_product_id_check", "whatnot_webhook_events_whatnot_order_id_check"):
        assert sql.count(f"add constraint {constraint}") == 1
    sales = (root / "backend/app/whatnot_sales.py").read_text(encoding="utf-8")
    assert "decimal_id" not in sales
