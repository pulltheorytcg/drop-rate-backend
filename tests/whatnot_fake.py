"""An in-memory Whatnot Seller API behind an ``httpx.MockTransport``. No network.

Speaks only the request and response shapes documented at
https://developers.whatnot.com (REST v2), so the real ``WhatnotClient`` is
exercised end to end by every test that uses it. Shared by the pytest unit
tests and tests/whatnot_channel_postgres.py.
"""
from __future__ import annotations

import base64
import csv
import hashlib
import hmac
import io
import json
import re
import time
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx

BASE = "/seller-api/rest/v2"
TOKEN = "wn_pat_tk_test-token-never-real"
WEBHOOK_SECRET = "wn_wh_" + base64.b64encode(bytes(range(1, 33))).decode()
SELLER_ID = "1234567"
REPORT_HOST = "reports.test.invalid"
REPORT_COLUMNS = (
    "transaction_completed_at_utc", "order_placed_at_utc", "seller_id", "transaction_type", "order_id",
    "listing_title", "quantity_sold", "sku", "transaction_currency", "transaction_amount", "buyer_paid",
    "original_item_price", "coupon_cost", "post_coupon_price", "seller_shipping_charge", "commission_fee",
    "commission_tax", "processing_fee", "processing_fee_tax", "ledger_transaction_id")


def sign(body: bytes, *, webhook_id: str, timestamp: str, secret: str = WEBHOOK_SECRET) -> str:
    """Standard Webhooks signature, as a sender computes it."""

    key = base64.b64decode(secret.removeprefix("wn_wh_"))
    signed = f"{webhook_id}.{timestamp}.".encode() + body
    return "v1," + base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()



def _recent_stamp() -> str:
    """An hour ago in Whatnot's timestamp format."""

    return (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z")

class FakeWhatnot:
    def __init__(self) -> None:
        self.products: dict[str, dict] = {}
        self.variants: dict[str, dict] = {}       # product id -> its one variant
        self.merch: dict[str, dict] = {}
        self.orders: dict[str, dict] = {}
        self.items: dict[str, list[dict]] = {}
        self.inventory_keys: dict[str, dict] = {}
        self.reports: dict[str, dict] = {}
        self.report_rows: list[dict] = []
        self.report_ready = True
        self.calls: list[tuple[str, str]] = []
        self.failures: list[dict] = []
        self.before: dict[tuple[str, str], object] = {}   # (method, path regex) -> callable run first
        self.tokens_seen: set[str] = set()
        # webhook id -> the event's own timestamp. Whatnot redelivers an event with the same id and the
        # very same body; rebuilding the body with a fresh "now" made the redelivery's bytes differ
        # whenever the clock crossed a second in between, and the API rightly answered 409.
        self.event_stamps: dict[str, str] = {}
        self._id = 5000
        self.transport = httpx.MockTransport(self._handle)

    # --- test controls ---------------------------------------------------

    def fail(self, method: str, pattern: str, status: int, *, times: int = 1, after_effect: bool = False,
             headers: dict | None = None, body: dict | None = None) -> None:
        """Answer the next ``times`` matching calls with ``status``. With ``after_effect`` the call is
        carried out first (a write that succeeded but whose answer was lost)."""

        self.failures.append({"method": method, "pattern": re.compile(pattern), "status": status,
                              "times": times, "after_effect": after_effect, "headers": headers or {},
                              "body": body or {"type": "internal-error" if status >= 500 else "rate-limited",
                                               "title": "x", "status": status}})

    def count(self, method: str | None = None, pattern: str = "") -> int:
        return sum(1 for m, p in self.calls if (method is None or m == method) and re.search(pattern, p))

    def quantity(self, product_id: str) -> int:
        return self.variants[product_id]["inventory"]["available_quantity"]

    def on_sale(self, product_id: str) -> bool:
        merch = self.merch.get(product_id) or {}
        return (merch.get("transaction_type") == "buy_it_now" and merch.get("reserved_for_live") is False
                and self.quantity(product_id) > 0)

    def by_sku(self, sku: str) -> list[str]:
        return [pid for pid, product in self.products.items() if product.get("external_id") == sku]

    def buy(self, product_id: str, *, status: str = "pending_fulfillment", quantity: int = 1,
            currency: str = "GBP", price: str | None = None) -> str:
        """A buyer buys the product on Whatnot. Returns the new order id."""

        order_id, item_id = self._new_id(), self._new_id()
        variant = self.variants.get(product_id)
        amount = price or (variant["price"]["amount"] if variant and variant.get("price") else "1.00")
        money = {"amount": amount, "currency": currency}
        self.orders[order_id] = {
            # An hour ago, not a fixed date: whatnot_fees flags a sale still without a fee after 3 days,
            # so a fixed date made the "not overdue yet" case fail once that date was 3 days old.
            "id": order_id, "status": status, "created_at": _recent_stamp(), "cancelled_at": None,
            "amounts": {"subtotal": money, "shipping": {"amount": "2.99", "currency": currency},
                        "tax": {"amount": "0.00", "currency": currency},
                        "applied_discount": {"amount": "0.00", "currency": currency}, "total": money}}
        self.items[order_id] = [{
            "id": item_id, "order_id": order_id, "product_id": product_id,
            "variant_id": variant["id"] if variant else self._new_id(),
            "product_external_id": (self.products.get(product_id) or {}).get("external_id"),
            "variant_external_id": variant.get("external_id") if variant else None,
            "purchased_item": {"title": "A title that must never decide the owner", "description": None,
                               "sku": variant.get("sku") if variant else None},
            "quantity": quantity, "unit_price": money, "price_includes_tax": True, "shipment_id": None}]
        if variant:
            variant["inventory"]["available_quantity"] = max(0, variant["inventory"]["available_quantity"] - 1)
        return order_id

    def webhook(self, order_id: str, *, topic: str = "orders.created", webhook_id: str | None = None,
                secret: str = WEBHOOK_SECRET, timestamp: int | None = None,
                seller_id: str = SELLER_ID) -> tuple[bytes, dict[str, str]]:
        """(raw body, headers) of a signed delivery for this order. Passing the ``webhook_id`` of an
        earlier delivery is a redelivery: the body is byte for byte the same unless the order changed."""

        webhook_id = webhook_id or str(uuid4())
        event_stamp = self.event_stamps.setdefault(webhook_id, _recent_stamp())
        body = json.dumps({"type": topic, "timestamp": event_stamp, "data": self.orders[order_id],
                           "version": "v2", "seller_id": seller_id}).encode()
        stamp = str(int(time.time()) if timestamp is None else timestamp)
        return body, {"webhook-id": webhook_id, "webhook-timestamp": stamp,
                      "webhook-signature": sign(body, webhook_id=webhook_id, timestamp=stamp, secret=secret),
                      "content-type": "application/json"}

    def earnings(self, order_id: str, sku: str, *, price: str, commission: str = "-0.20", tax: str = "-0.04",
                 processing: str = "-0.10", processing_tax: str = "-0.02", currency: str = "GBP",
                 coupon: str = "0.00", quantity: str = "1") -> None:
        """Add one ORDER_EARNINGS row to the financial report."""

        self.report_rows.append({
            "transaction_type": "ORDER_EARNINGS", "order_id": order_id, "sku": sku, "quantity_sold": quantity,
            "transaction_currency": currency, "original_item_price": price, "coupon_cost": coupon,
            "post_coupon_price": price, "commission_fee": commission, "commission_tax": tax,
            "processing_fee": processing, "processing_fee_tax": processing_tax, "seller_id": SELLER_ID,
            "listing_title": "Another title, also never used"})

    # --- the API ---------------------------------------------------------

    def _new_id(self) -> str:
        self._id += 1
        return str(self._id)

    @staticmethod
    def _json(status: int, body: object, headers: dict | None = None) -> httpx.Response:
        return httpx.Response(status, json=body, headers={"X-Request-ID": "req-test", **(headers or {})})

    def _page(self, request: httpx.Request, rows: list[dict]) -> httpx.Response:
        limit = int(request.url.params.get("limit", "20"))
        assert 1 <= limit <= 50, "documented page limit is 50"
        start = int(request.url.params.get("cursor", "0"))
        chunk = rows[start:start + limit]
        more = start + limit < len(rows)
        return self._json(200, {"data": chunk, "next_cursor": str(start + limit) if more else None})

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == REPORT_HOST:
            self.calls.append((request.method, f"report:{request.url.path}"))
            assert "authorization" not in request.headers, "the API token was sent to the report host"
            out = io.StringIO()
            writer = csv.DictWriter(out, fieldnames=REPORT_COLUMNS, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(self.report_rows)
            return httpx.Response(200, text=out.getvalue())
        assert request.url.host == "api.whatnot.com" and request.url.path.startswith(BASE), request.url
        path = request.url.path[len(BASE):]
        self.calls.append((request.method, path))
        self.tokens_seen.add(request.headers.get("authorization", ""))
        if request.headers.get("authorization") != f"Bearer {TOKEN}":
            return self._json(401, {"type": "unauthenticated", "title": "x", "status": 401})
        for key, hook in list(self.before.items()):
            if key[0] == request.method and re.search(key[1], path):
                del self.before[key]
                hook()
        failure = next((f for f in self.failures
                        if f["method"] == request.method and f["pattern"].search(path) and f["times"] > 0), None)
        if failure and not failure["after_effect"]:
            failure["times"] -= 1
            return self._json(failure["status"], failure["body"], failure["headers"])
        response = self._route(request, path)
        if failure:
            failure["times"] -= 1
            return self._json(failure["status"], failure["body"], failure["headers"])
        return response

    def _route(self, request: httpx.Request, path: str) -> httpx.Response:
        method = request.method
        body = json.loads(request.content) if request.content else None
        if (method, path) == ("GET", "/users/me"):
            return self._json(200, {"id": SELLER_ID, "username": "droprate", "seller_currency": "GBP",
                                    "country_code": "GB", "can_go_live": True})
        if (method, path) == ("GET", "/shipping/dimension_profiles"):
            return self._page(request, [{"id": "77", "name": "Single card"}])
        if (method, path) == ("POST", "/products"):
            for required in ("title", "category", "dimension_profile"):
                if not body.get(required):
                    return self._json(422, {"detail": [{"loc": ["body", required], "msg": "required", "type": "missing"}]})
            product_id, variant_id = self._new_id(), self._new_id()
            self.products[product_id] = {"id": product_id, "status": "draft", **body}
            self.variants[product_id] = {"id": variant_id, "product_id": product_id, "sku": None,
                                         "external_id": None, "price": None,
                                         "inventory": {"available_quantity": 0}}
            self.merch[product_id] = {"transaction_type": None, "reserved_for_live": True, "sudden_death": False,
                                      "active_in_shows": []}
            return self._json(201, self.products[product_id])
        if (method, path) == ("GET", "/products"):
            return self._page(request, list(reversed(list(self.products.values()))))
        if (method, path) == ("GET", "/orders"):
            return self._page(request, list(reversed(list(self.orders.values()))))
        if (method, path) == ("POST", "/inventory/set"):
            results = []
            for item in body["items"]:
                assert set(item) == {"variant_id", "quantity", "idempotency_key"}, item
                variant = next((v for v in self.variants.values() if v["id"] == item["variant_id"]), None)
                if variant is None:
                    results.append({**item, "status": "variant_not_found"})
                    continue
                seen = self.inventory_keys.get(item["idempotency_key"])
                if seen is not None:
                    results.append({**seen, "status": "already_applied"})
                    continue
                previous = variant["inventory"]["available_quantity"]
                variant["inventory"]["available_quantity"] = item["quantity"]
                done = {"variant_id": item["variant_id"], "idempotency_key": item["idempotency_key"],
                        "status": "applied", "previous_quantity": previous, "new_quantity": item["quantity"]}
                self.inventory_keys[item["idempotency_key"]] = done
                results.append(done)
            return self._json(207, {"results": results})
        if (method, path) == ("POST", "/reports"):
            parameters = body["report_parameters"]
            assert parameters["report_type"] == "seller_financial_report", parameters
            for field in ("start_date", "end_date"):
                assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", parameters[field]), parameters
            key = json.dumps(parameters, sort_keys=True)
            report = next((r for r in self.reports.values() if r["_key"] == key), None)
            if report is None:
                report_id = str(uuid4())
                report = {"id": report_id, "_key": key, "report_type": "seller_financial_report"}
                self.reports[report_id] = report
            return self._json(201, self._report(report))

        match = re.fullmatch(r"/reports/([0-9a-f-]{36})", path)
        if match and method == "GET":
            return self._json(200, self._report(self.reports[match.group(1)]))
        match = re.fullmatch(r"/products/(\d+)", path)
        if match:
            product = self.products.get(match.group(1))
            if product is None:
                return self._json(404, {"type": "product-not-found", "title": "x", "status": 404})
            if method == "PATCH":
                product.update(body)
            return self._json(200, product)
        match = re.fullmatch(r"/products/(\d+)/variants", path)
        if match:
            variant = self.variants.get(match.group(1))
            if variant is None:
                return self._json(404, {"type": "product-not-found", "title": "x", "status": 404})
            if method == "GET":
                return self._page(request, [variant])
            assert body["allow_partial_updates"] is False and len(body["variants"]) == 1, body
            patch = body["variants"][0]
            if patch["id"] != variant["id"]:
                return self._json(207, {"variants": [], "errors": [{"id": patch["id"], "message": "not found"}]})
            variant.update({key: value for key, value in patch.items() if key != "id"})
            return self._json(207, {"variants": [variant], "errors": []})
        match = re.fullmatch(r"/merchandising/products/(\d+)", path)
        if match:
            product_id = match.group(1)
            if product_id not in self.products:
                return self._json(404, {"type": "product-not-found", "title": "x", "status": 404})
            if method == "POST":
                assert body == {"transaction_type": "buy_it_now", "reserve_for_live": False}, body
                product, variant = self.products[product_id], self.variants[product_id]
                if not (variant.get("price") and variant["inventory"]["available_quantity"] > 0
                        and product.get("description") and product.get("media")):
                    return self._json(422, {"type": "product-not-publishable", "title": "x", "status": 422})
                self.merch[product_id].update({"transaction_type": "buy_it_now", "reserved_for_live": False})
                product["status"] = "published"
            return self._json(200, self.merch[product_id])
        match = re.fullmatch(r"/orders/(\d+)", path)
        if match and method == "GET":
            order = self.orders.get(match.group(1))
            if order is None:
                return self._json(404, {"type": "order-not-found", "title": "x", "status": 404})
            return self._json(200, order)
        match = re.fullmatch(r"/orders/(\d+)/items", path)
        if match and method == "GET":
            return self._page(request, self.items.get(match.group(1), []))
        raise AssertionError(f"The client called an operation the documentation does not have: {method} {path}")

    def _report(self, report: dict) -> dict:
        ready = self.report_ready
        return {"id": report["id"], "report_type": report["report_type"],
                "status": "completed" if ready else "pending", "report_parameters": None,
                "report_url": f"https://{REPORT_HOST}/financial/{report['id']}.csv?sig=x" if ready else None,
                "created_at": "2026-12-03T10:00:00.000Z", "updated_at": "2026-12-03T10:00:00.000Z"}
