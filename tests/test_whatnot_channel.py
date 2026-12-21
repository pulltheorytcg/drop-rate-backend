"""Whatnot channel unit tests. No network (httpx.MockTransport) and no database.

The end-to-end scenarios (publish, shared stock, orders, fees, money) run on
PostgreSQL in tests/whatnot_channel_postgres.py; this file covers what needs
no database: the HTTP client, webhook signatures, the off switches, listing
content, the stock-image rule, and guards on the migration, grants and wiring.
"""
from __future__ import annotations

import ast
import asyncio
import json
import logging
import re
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from app import auto_payouts, channel_alerts, whatnot_client, whatnot_fees, whatnot_sales
from app.media_resolver import FIRST_PARTY_CAPTURE, resolve_media
from app.settings import Settings
from app.whatnot_client import WhatnotApiError, WhatnotClient

from test_media_resolver import _asset, _item
from whatnot_fake import SELLER_ID, TOKEN, WEBHOOK_SECRET, FakeWhatnot, sign

# A seller's own photo that did not come from the scanner (scan_photo_rule.py).
SELLER_PHOTO = '{"filename": "own-photo.jpg"}'

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "backend" / "app"
MIGRATIONS = ROOT / "database" / "migrations"
MIGRATION = MIGRATIONS / "20261204120000_whatnot_channel_v1.sql"
GRANTS = ROOT / "tests" / "fixtures" / "tcg_api_production_grants.json"
TABLES = ("whatnot_inventory_links", "whatnot_order_item_links", "whatnot_webhook_events")

# Every operation the client may call, exactly as Whatnot's REST v2 reference lists it
# (https://developers.whatnot.com/api-reference, read 3 Dec 2026).
DOCUMENTED_OPERATIONS = {
    ("GET", "/users/me"), ("GET", "/shipping/dimension_profiles"),
    ("POST", "/products"), ("GET", "/products"), ("GET", "/products/{id}"), ("PATCH", "/products/{id}"),
    ("GET", "/products/{id}/variants"), ("PATCH", "/products/{id}/variants"),
    ("POST", "/inventory/set"),
    ("GET", "/merchandising/products/{id}"), ("POST", "/merchandising/products/{id}"),
    ("GET", "/orders"), ("GET", "/orders/{id}"), ("GET", "/orders/{id}/items"),
    ("POST", "/reports"), ("GET", "/reports/{id}"),
}


def run(coroutine):
    return asyncio.run(coroutine)


class Sleeps:
    def __init__(self):
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


def client_for(handler=None, *, fake: FakeWhatnot | None = None, sleep=None, token=TOKEN, **kwargs):
    transport = fake.transport if fake else httpx.MockTransport(handler)
    return WhatnotClient(api_token=token, transport=transport, sleep=sleep or Sleeps(),
                         min_interval_seconds=kwargs.pop("min_interval_seconds", 0), **kwargs)


def problem(status: int, slug: str, headers: dict | None = None) -> httpx.Response:
    return httpx.Response(status, json={"type": slug, "title": "t", "status": status, "detail": "secret detail"},
                          headers={"X-Request-ID": "req-1", **(headers or {})})


# --------------------------------------------------------------------------- client

def test_requests_carry_the_bearer_token_and_only_use_documented_operations():
    fake = FakeWhatnot()
    client = client_for(fake=fake)

    async def go():
        assert (await client.get_me()) == {"id": SELLER_ID, "seller_currency": "GBP", "country_code": "GB"}
        product = await client.create_product({"title": "t", "category": {"id": "2"},
                                               "dimension_profile": {"id": "77"}, "external_id": "INV-1"})
        variant = (await client.list_variants(product["id"]))[0]
        await client.update_variant(product["id"], {"id": variant["id"], "sku": "INV-1",
                                                    "price": {"amount": "5.00", "currency": "GBP"}})
        first = await client.set_inventory(variant["id"], 1, "key-1")
        again = await client.set_inventory(variant["id"], 1, "key-1")
        assert (first["status"], again["status"]) == ("applied", "already_applied")
        assert (await client.list_products(max_pages=3)) == ([fake.products[product["id"]]], True)

    run(go())
    assert fake.tokens_seen == {f"Bearer {TOKEN}"}


def test_every_request_in_the_client_is_a_documented_operation_and_cites_its_page():
    source = (APP / "whatnot_client.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    seen = set()
    for call in ast.walk(tree):
        if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                and call.func.attr in {"_request", "_pages"}):
            continue
        args = call.args
        if call.func.attr == "_pages":
            method, path_node = "GET", args[0]
        else:
            method, path_node = args[0].value, args[1]
        if isinstance(path_node, ast.Name):      # _pages forwarding its own ``path`` argument
            continue
        path = (path_node.value if isinstance(path_node, ast.Constant)
                else "".join(part.value if isinstance(part, ast.Constant) else "{id}" for part in path_node.values))
        seen.add((method, path))
    assert seen == DOCUMENTED_OPERATIONS, seen ^ DOCUMENTED_OPERATIONS
    # No endpoint is invented: each public method's docstring names its documentation page.
    client = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "WhatnotClient")
    for method in client.body:
        if isinstance(method, ast.AsyncFunctionDef) and not method.name.startswith("_"):
            assert "https://developers.whatnot.com/" in (ast.get_docstring(method) or ""), method.name
    assert whatnot_client.WHATNOT_API_BASE_URL == "https://api.whatnot.com/seller-api/rest/v2"
    for forbidden in ("graphql", "sandbox", "generate_label", "/cancel"):
        assert forbidden not in source.lower().replace("no sandbox", ""), forbidden


def test_429_is_retried_after_the_wait_whatnot_asks_for():
    answers = [problem(429, "rate-limited", {"Retry-After": "3"}), problem(429, "rate-limited"),
               httpx.Response(200, json={"id": "9", "status": "pending"})]
    sleeps = Sleeps()
    client = client_for(lambda request: answers.pop(0), sleep=sleeps)
    assert run(client.get_order("9"))["id"] == "9"
    assert len(sleeps.calls) == 2 and sleeps.calls[0] >= 3 and sleeps.calls[1] >= 2   # Retry-After, then backoff


def test_429_and_5xx_give_up_after_a_bounded_number_of_tries():
    for status, slug, reason in ((429, "rate-limited", whatnot_client.RATE_LIMITED),
                                 (503, "service-unavailable", whatnot_client.SERVER_ERROR)):
        calls = []

        def handler(request, status=status, slug=slug):
            calls.append(request.url.path)
            return problem(status, slug, {"Retry-After": "999999"})

        sleeps = Sleeps()
        with pytest.raises(WhatnotApiError) as caught:
            run(client_for(handler, sleep=sleeps).get_order("9"))
        error = caught.value
        assert (error.reason, error.retryable, error.status_code, error.problem_type) == (reason, True, status, slug)
        assert len(calls) == whatnot_client.MAX_ATTEMPTS == 4
        assert max(sleeps.calls) <= whatnot_client.MAX_RETRY_AFTER_SECONDS + 1   # an absurd Retry-After is capped
        assert error.request_id == "req-1"


def test_creating_a_product_is_never_replayed_after_a_5xx_or_timeout_but_is_after_a_429():
    for failure in (lambda request: problem(500, "internal-error"),
                    lambda request: (_ for _ in ()).throw(httpx.ReadTimeout("slow"))):
        calls = []

        def handler(request, failure=failure):
            calls.append(1)
            return failure(request)

        with pytest.raises(WhatnotApiError) as caught:
            run(client_for(handler).create_product({"title": "t"}))
        assert caught.value.reason == whatnot_client.OUTCOME_UNKNOWN and len(calls) == 1
    answers = [problem(429, "rate-limited"), httpx.Response(201, json={"id": "12"})]
    assert run(client_for(lambda request: answers.pop(0)).create_product({"title": "t"}))["id"] == "12"


def test_timeouts_and_network_errors_are_retried_then_typed():
    for raised, reason in ((httpx.ConnectTimeout("t"), whatnot_client.TIMEOUT),
                           (httpx.ConnectError("n"), whatnot_client.NETWORK)):
        calls = []

        def handler(request, raised=raised):
            calls.append(1)
            raise raised

        with pytest.raises(WhatnotApiError) as caught:
            run(client_for(handler).get_order("9"))
        assert caught.value.reason == reason and caught.value.retryable and len(calls) == 4


@pytest.mark.parametrize("status,slug,reason", [
    (401, "unauthenticated", whatnot_client.UNAUTHENTICATED), (403, "missing-scope", whatnot_client.FORBIDDEN),
    (404, "order-not-found", whatnot_client.NOT_FOUND), (409, "product-not-deletable", whatnot_client.CONFLICT),
    (422, "invalid-parameter", whatnot_client.VALIDATION), (418, "teapot", whatnot_client.UNEXPECTED_STATUS)])
def test_client_errors_are_not_retried_and_carry_our_own_reason_code(status, slug, reason):
    calls = []

    def handler(request):
        calls.append(1)
        return problem(status, slug)

    with pytest.raises(WhatnotApiError) as caught:
        run(client_for(handler).get_order("9"))
    error = caught.value
    assert (error.reason, error.retryable, error.problem_type, len(calls)) == (reason, False, slug, 1)
    assert "secret detail" not in str(error) and "secret detail" not in error.detail


@pytest.mark.parametrize("answer", [
    httpx.Response(200, text="<html>not json</html>"),
    httpx.Response(200, json={"id": "10"}),                   # a different order
    httpx.Response(200, json=["not", "an", "object"]),
])
def test_invalid_provider_data_is_refused(answer):
    with pytest.raises(WhatnotApiError) as caught:
        run(client_for(lambda request: answer).get_order("9"))
    assert caught.value.reason == whatnot_client.INVALID_RESPONSE


def test_invalid_pages_ids_and_batch_results_are_refused():
    cases = {
        "page": (lambda c: c.list_recent_orders(max_pages=1), httpx.Response(200, json={"data": "x"})),
        "cursor": (lambda c: c.list_recent_orders(max_pages=2), httpx.Response(200, json={"data": [], "next_cursor": 5})),
        "variant id": (lambda c: c.list_variants("5"), httpx.Response(200, json={"data": [{"id": "a b"}], "next_cursor": None})),
        "product id": (lambda c: c.create_product({}), httpx.Response(201, json={"id": "../1"})),
        "batch": (lambda c: c.update_variant("5", {"id": "6"}), httpx.Response(207, json={"variants": [{"id": "7"}], "errors": []})),
        "inventory": (lambda c: c.set_inventory("6", 0, "k"), httpx.Response(207, json={"results": [{"variant_id": "8"}]})),
    }
    for name, (call, answer) in cases.items():
        with pytest.raises(WhatnotApiError) as caught:
            run(call(client_for(lambda request, answer=answer: answer)))
        assert caught.value.reason == whatnot_client.INVALID_RESPONSE, name
    with pytest.raises(WhatnotApiError) as caught:       # an id that is not a decimal never reaches the URL
        run(client_for(lambda request: pytest.fail("called")).get_order("9/../../x"))
    assert caught.value.reason == whatnot_client.INVALID_RESPONSE
    for status, reason in (("not_editable", whatnot_client.CONFLICT), ("variant_not_found", whatnot_client.CONFLICT)):
        answer = httpx.Response(207, json={"results": [{"variant_id": "6", "status": status}]})
        with pytest.raises(WhatnotApiError) as caught:
            run(client_for(lambda request, answer=answer: answer).set_inventory("6", 0, "k"))
        assert caught.value.reason == reason
    partial = httpx.Response(207, json={"variants": [], "errors": [{"id": "6", "message": "bad price"}]})
    with pytest.raises(WhatnotApiError) as caught:
        run(client_for(lambda request: partial).update_variant("5", {"id": "6"}))
    assert caught.value.reason == whatnot_client.VALIDATION


def test_requests_are_paced_below_the_documented_ten_per_second():
    # https://developers.whatnot.com/getting-started/rate-limits: 10 requests per second.
    assert whatnot_client.MIN_REQUEST_INTERVAL_SECONDS >= 0.1
    now = [100.0]
    sleeps = Sleeps()

    async def sleep(seconds):
        await sleeps(seconds)
        now[0] += seconds

    client = client_for(lambda request: httpx.Response(200, json={"id": "9"}), sleep=sleep,
                        clock=lambda: now[0], min_interval_seconds=whatnot_client.MIN_REQUEST_INTERVAL_SECONDS)

    async def burst():
        await asyncio.gather(*(client.get_order("9") for _ in range(5)))

    run(burst())
    assert len(sleeps.calls) == 4 and sum(sleeps.calls) == pytest.approx(4 * 0.2)


def test_the_token_never_reaches_a_log_an_error_or_another_host(caplog):
    client = client_for(lambda request: problem(500, "internal-error"))
    with caplog.at_level(logging.DEBUG), pytest.raises(WhatnotApiError) as caught:
        run(client.get_order("9"))
    assert TOKEN not in caplog.text and TOKEN not in repr(client) and TOKEN not in str(caught.value)
    assert TOKEN not in repr(caught.value.__dict__)
    # The report download goes to an undocumented host: https only, and without the token.
    fake = FakeWhatnot()
    fake.earnings("1", "S", price="1.00")
    text = run(client_for(fake=fake).download_report("https://reports.test.invalid/financial/x.csv?sig=1"))
    assert "ORDER_EARNINGS" in text
    for bad in ("http://reports.test.invalid/x.csv", "https://user:pw@reports.test.invalid/x", "file:///etc/passwd", ""):
        with pytest.raises(WhatnotApiError):
            run(client_for(lambda request: pytest.fail("called")).download_report(bad))


def test_no_token_means_not_configured_and_names_are_all_that_appear_in_code():
    with pytest.raises(WhatnotApiError) as caught:
        whatnot_client.whatnot_client(SimpleNamespace(whatnot_api_token=None))
    assert caught.value.reason == whatnot_client.NOT_CONFIGURED
    for name in ("whatnot_client.py", "whatnot_sales.py", "whatnot_fees.py", "settings.py"):
        source = (APP / name).read_text(encoding="utf-8")
        assert not re.search(r"wn_(pat|access)_tk_[A-Za-z0-9]{6,}", source), name
        assert not re.search(r"wn_wh_[A-Za-z0-9+/=]{8,}", source), name


def test_switches_default_to_off(monkeypatch):
    for name, value in (("TCG_DATABASE_URL", "postgresql://example"),
                        ("TCG_AUTH_ISSUER", "https://example.test/auth/v1"),
                        ("TCG_AUTH_AUDIENCE", "authenticated"),
                        ("TCG_SUPABASE_PUBLISHABLE_KEY", "sb_publishable_test")):
        monkeypatch.setenv(name, value)
    for name in ("TCG_WHATNOT_API_TOKEN", "TCG_WHATNOT_WEBHOOK_SECRET", "TCG_WHATNOT_SELLER_ID",
                 "TCG_WHATNOT_DIMENSION_PROFILE_ID", "TCG_WHATNOT_PUBLISH_ENABLED",
                 "TCG_WHATNOT_SELLER_SYNC_ENABLED", "TCG_WHATNOT_FEE_RECORDING_ENABLED",
                 "TCG_WHATNOT_PRICE_MARKUP_BPS"):
        monkeypatch.delenv(name, raising=False)
    settings = Settings.from_env()
    assert (settings.whatnot_publish_enabled, settings.whatnot_seller_sync_enabled,
            settings.whatnot_fee_recording_enabled) == (False, False, False)
    assert settings.whatnot_api_token is None and settings.whatnot_webhook_secret is None
    assert settings.whatnot_price_markup_bps == 0
    assert whatnot_sales.channel_status(settings)["connection_status"] == "NOT_CONNECTED"
    assert not whatnot_sales.sync_enabled(settings) and not whatnot_fees.fee_recording_enabled(settings)
    monkeypatch.setenv("TCG_WHATNOT_PUBLISH_ENABLED", "true")
    monkeypatch.setenv("TCG_WHATNOT_SELLER_SYNC_ENABLED", "true")
    on = Settings.from_env()
    assert on.whatnot_publish_enabled and on.whatnot_seller_sync_enabled
    # Switches without a token still reach nothing.
    assert not whatnot_sales.sync_enabled(on)
    assert "TCG_WHATNOT_API_TOKEN" in whatnot_sales._publish_missing(on)


# --------------------------------------------------------------------------- off means no call

class Untouchable:
    """Stands in for the database pool: any use at all fails the test."""

    def __getattr__(self, name):
        raise AssertionError(f"the database pool was used ({name}) while Whatnot is switched off")


def test_with_the_switches_off_nothing_is_read_written_or_sent(monkeypatch):
    def no_client(settings):
        raise AssertionError("a Whatnot client was built while Whatnot is switched off")

    pool = Untouchable()
    for off in (SimpleNamespace(),                                              # the default: nothing set
                SimpleNamespace(whatnot_api_token=TOKEN, whatnot_webhook_secret=WEBHOOK_SECRET,
                                whatnot_dimension_profile_id="77", whatnot_fee_recording_enabled=True,
                                whatnot_publish_enabled=True, whatnot_seller_sync_enabled=False)):
        monkeypatch.setattr(whatnot_sales, "get_settings", lambda off=off: off)
        monkeypatch.setattr(whatnot_fees, "get_settings", lambda off=off: off)
        monkeypatch.setattr(whatnot_sales, "_client", no_client)
        monkeypatch.setattr(whatnot_fees, "whatnot_client", no_client)

        async def go():
            with pytest.raises(HTTPException) as refused:
                await whatnot_sales.publish_inventory_to_whatnot(
                    pool, inventory_id=uuid4(), expected_version=1, user_id=uuid4(), request_id="r")
            assert refused.value.status_code == 409
            assert "TCG_WHATNOT_SELLER_SYNC_ENABLED" in refused.value.detail["missing"]
            ids = [str(uuid4())]
            await whatnot_sales.withdraw_whatnot_for_inventory(pool, ids, reason="SHOPIFY_SOLD")
            await whatnot_sales.restore_whatnot_after_shopify_release(pool, ids)
            for action in ("PENDING_ORDER_RESERVED", "PAID_ORDER_RECORDED", "PENDING_ORDER_RELEASED"):
                await whatnot_sales.sync_whatnot_after_shopify_result(
                    pool, {"action": action, "items": [{"inventory_id": ids[0]}]})
            assert await whatnot_sales.process_whatnot_order(pool, "5") == {"action": "SYNC_OFF"}
            assert not any((await whatnot_sales.reconcile_whatnot_orders(pool)).values())
            assert await whatnot_fees.run_whatnot_fee_pass(pool, uuid4()) == {}
            status = await whatnot_sales.whatnot_seller_status()
            assert status["account"] is None and status["account_error"] is None

        run(go())


def test_publishing_needs_the_stock_switch_too_so_a_listing_can_always_be_taken_down():
    ready = dict(whatnot_api_token=TOKEN, whatnot_webhook_secret=WEBHOOK_SECRET, whatnot_dimension_profile_id="77")
    assert whatnot_sales._publish_missing(SimpleNamespace(**ready, whatnot_publish_enabled=True)) == [
        "TCG_WHATNOT_SELLER_SYNC_ENABLED"]
    assert whatnot_sales._publish_missing(SimpleNamespace(**ready, whatnot_seller_sync_enabled=True)) == [
        "TCG_WHATNOT_PUBLISH_ENABLED"]
    assert whatnot_sales._publish_missing(
        SimpleNamespace(**ready, whatnot_publish_enabled=True, whatnot_seller_sync_enabled=True)) == []
    missing = whatnot_sales._publish_missing(SimpleNamespace(whatnot_publish_enabled=True,
                                                             whatnot_seller_sync_enabled=True))
    assert missing == ["TCG_WHATNOT_API_TOKEN", "TCG_WHATNOT_WEBHOOK_SECRET", "TCG_WHATNOT_DIMENSION_PROFILE_ID"]


# --------------------------------------------------------------------------- webhook signature

# The worked example on https://developers.whatnot.com/getting-started/webhooks
# ("Verifying without a library"). The secret is Whatnot's published sample, not a real one.
DOCS_SECRET = "wn_wh_" + "AQIDBAUGBwgJCgsMDQ4PEBESExQVFhcYGRobHB0eHyA="
DOCS_ID = "0b7e4f6c-3d1a-4a8e-9f2b-5c6d7e8f9a0b"
DOCS_TIMESTAMP = "1792512005"
DOCS_SIGNATURE = "v1,8m/VX9GLLqhNZJndMpPw7OTUKSDI4szDXAmIFY8ffBI="
DOCS_BODY = (b'{"type": "shows.started", "timestamp": "2026-10-20T16:00:00.123Z", "data": {"show_id": '
             b'"9b2f6c1e-4d3a-4f8b-a1c2-3d4e5f6a7b8c"}, "version": "v2", "seller_id": "1234567"}')


def verify(body=DOCS_BODY, *, webhook_id=DOCS_ID, timestamp=DOCS_TIMESTAMP, signature=DOCS_SIGNATURE,
           secret=DOCS_SECRET, now=float(DOCS_TIMESTAMP)):
    return whatnot_sales.verify_whatnot_signature(body, webhook_id=webhook_id, timestamp=timestamp,
                                                  signature_header=signature, secret=secret, now=now)


def test_the_documentation_example_verifies():
    assert verify() is True
    assert sign(DOCS_BODY, webhook_id=DOCS_ID, timestamp=DOCS_TIMESTAMP, secret=DOCS_SECRET) == DOCS_SIGNATURE
    # Several signatures (secret rotation): any one valid entry is enough.
    assert verify(signature=f"v1,AAAA {DOCS_SIGNATURE}") is True
    assert verify(now=float(DOCS_TIMESTAMP) + 299) is True and verify(now=float(DOCS_TIMESTAMP) - 299) is True


@pytest.mark.parametrize("change", [
    {"body": DOCS_BODY + b" "}, {"body": DOCS_BODY.replace(b"1234567", b"7654321")}, {"body": b""},
    {"webhook_id": "0b7e4f6c-3d1a-4a8e-9f2b-5c6d7e8f9a0c"}, {"webhook_id": None}, {"webhook_id": ""},
    {"timestamp": "1792512006"}, {"timestamp": None}, {"timestamp": "soon"}, {"timestamp": "-1792512005"},
    {"signature": None}, {"signature": ""}, {"signature": "8m/VX9GLLqhNZJndMpPw7OTUKSDI4szDXAmIFY8ffBI="},
    {"signature": "v2,8m/VX9GLLqhNZJndMpPw7OTUKSDI4szDXAmIFY8ffBI="}, {"signature": "v1,"},
    {"signature": "v1,AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="},
    {"secret": None}, {"secret": ""}, {"secret": "AQIDBAUGBwgJCgsMDQ4PEBESExQVFhcYGRobHB0eHyA="},
    {"secret": "wn_wh_not base64!"}, {"secret": "wn_wh_"}, {"secret": "wn_wh_AQID"},
    {"now": float(DOCS_TIMESTAMP) + 301}, {"now": float(DOCS_TIMESTAMP) - 301},
])
def test_anything_unsigned_altered_or_stale_fails_verification(change):
    assert verify(**change) is False


def test_the_webhook_route_rejects_before_it_touches_the_database(monkeypatch):
    settings = SimpleNamespace(whatnot_webhook_secret=WEBHOOK_SECRET, whatnot_seller_id=SELLER_ID)
    monkeypatch.setattr(whatnot_sales, "get_settings", lambda: settings)
    app = FastAPI()
    app.include_router(whatnot_sales.router)
    app.state.db_pool = Untouchable()
    fake = FakeWhatnot()
    order = fake.buy("999")

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t.invalid") as http:
            body, headers = fake.webhook(order)
            unsigned = {"content-type": "application/json"}
            assert (await http.post("/api/v1/whatnot/webhooks", content=body, headers=unsigned)).status_code == 401
            bad = {**headers, "webhook-signature": "v1,AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="}
            assert (await http.post("/api/v1/whatnot/webhooks", content=body, headers=bad)).status_code == 401
            assert (await http.post("/api/v1/whatnot/webhooks", content=body + b"x", headers=headers)).status_code == 401
            old, old_headers = fake.webhook(order, timestamp=1_700_000_000)
            assert (await http.post("/api/v1/whatnot/webhooks", content=old, headers=old_headers)).status_code == 401
            assert (await http.post("/api/v1/whatnot/webhooks", content=b"", headers=headers)).status_code == 413
            other, other_headers = fake.webhook(order, seller_id="7654321")
            assert (await http.post("/api/v1/whatnot/webhooks", content=other, headers=other_headers)).status_code == 409
            settings.whatnot_webhook_secret = None          # not configured: refuse, never accept unsigned
            assert (await http.post("/api/v1/whatnot/webhooks", content=body, headers=headers)).status_code == 503

    run(go())
    assert fake.calls == []


def test_signature_verification_cannot_be_switched_off():
    source = (APP / "whatnot_sales.py").read_text(encoding="utf-8")
    route = source[source.index('@router.post("/webhooks"'):source.index("# --- Reconciliation")]
    assert route.index("verify_whatnot_signature(") < route.index("json.loads(body)") < route.index("insert into")
    assert "hmac.compare_digest" in source and "WEBHOOK_TOLERANCE_SECONDS = 5 * 60" in source
    for bypass in ("skip_signature", "verify=False", "signature_optional", "DISABLE", "insecure"):
        assert bypass not in source
    migration = MIGRATION.read_text(encoding="utf-8")
    assert re.search(r"signature_verified boolean not null[^,]*check\s*\(signature_verified\)", migration, re.I)


# --------------------------------------------------------------------------- listing content and orders

ITEM = {"inventory_code": "INV-000123", "name": "Pikachu", "game": "Pokemon", "set_name": "Base Set",
        "card_number": "58/102", "variant": "Holo", "rarity": "Common", "language": "English",
        "condition": "Near Mint"}
SETTINGS = SimpleNamespace(whatnot_dimension_profile_id="77", whatnot_price_markup_bps=0)


def test_the_product_carries_the_exact_inventory_code_and_only_documented_fields():
    payload = whatnot_sales._product_payload(ITEM, image_urls=["https://cdn.shopify.com/a.jpg"], settings=SETTINGS)
    assert set(payload) == {"title", "description", "external_id", "category", "dimension_profile", "media"}
    assert payload["external_id"] == "INV-000123" and "INV-000123" in payload["description"]
    assert payload["category"] == {"id": "2"} and payload["dimension_profile"] == {"id": "77"}
    assert payload["media"] == [{"url": "https://cdn.shopify.com/a.jpg"}]
    assert len(payload["title"]) <= 80 and payload["title"].startswith("Pikachu 58/102 Base Set")
    assert "stock image" in payload["description"]
    long_title = whatnot_sales._title({**ITEM, "name": "N" * 70, "set_name": "S" * 40})
    assert long_title == "N" * 70 + " 58/102"


def test_a_game_without_a_known_whatnot_category_is_not_listed():
    assert whatnot_sales._category_id({"game": " pokémon "}) == "2"
    assert whatnot_sales._category_id({"game": "One Piece"}) == "567"
    assert whatnot_sales._category_id({"game": "Some New Game"}) is None
    assert whatnot_sales._category_id({"game": None}) is None


def test_the_listing_price_is_the_store_price_plus_the_markup_and_matches_the_database_formula():
    price = whatnot_sales.whatnot_listing_price
    assert price(1500, SETTINGS) == 1500 and price(100, SETTINGS) == 100
    assert price(1500, SimpleNamespace(whatnot_price_markup_bps=1000)) == 1650
    assert price(999, SimpleNamespace(whatnot_price_markup_bps=1250)) == 1124      # 1123.875 rounds half up
    with pytest.raises(ValueError):
        price(99, SETTINGS)
    assert whatnot_sales._money(1650) == {"amount": "16.50", "currency": "GBP"}
    assert "greatest(100,(p_store_price_minor*(10000+p_markup_bps)+5000)/10000)" in MIGRATION.read_text(encoding="utf-8")


def line(**changes):
    item = {"id": "71", "order_id": "70", "product_id": "60", "quantity": 1,
            "unit_price": {"amount": "15.00", "currency": "GBP"},
            "purchased_item": {"title": "Charizard owned by someone else", "sku": "INV-OTHER"}}
    item.update(changes)
    return item


def test_order_lines_use_ids_and_money_never_the_title():
    assert whatnot_sales.order_lines("70", [line()]) == [
        {"product_id": "60", "order_item_id": "71", "sale_price_minor": 1500}]


@pytest.mark.parametrize("bad", [
    {"quantity": 2}, {"quantity": 0}, {"quantity": True}, {"quantity": "1"},
    {"unit_price": {"amount": "15.00", "currency": "USD"}}, {"unit_price": {"amount": "15.005", "currency": "GBP"}},
    {"unit_price": {"amount": "0.00", "currency": "GBP"}}, {"unit_price": {"amount": "NaN", "currency": "GBP"}},
    {"unit_price": {"amount": "-15.00", "currency": "GBP"}}, {"unit_price": None}, {"unit_price": "15.00"},
    {"product_id": None}, {"product_id": "a b"}, {"id": ""}, {"order_id": "71"},
])
def test_invalid_order_lines_are_refused(bad):
    with pytest.raises(ValueError):
        whatnot_sales.order_lines("70", [line(**bad)])


def test_an_order_with_no_lines_is_refused():
    with pytest.raises(ValueError):
        whatnot_sales.order_lines("70", [])


# --------------------------------------------------------------------------- stock images only

def scan_photo(side="FRONT", asset_id="scan"):
    photo = _asset(asset_id=asset_id, scope="INVENTORY_ITEM", side=side, inventory_id="inventory-1",
                   catalogue_id=None, rights_tier=FIRST_PARTY_CAPTURE, capture_context="RAW_UNSLEEVED")
    photo.update(owner_id="owner-a", source_type="FOUNDER_UPLOAD", source_reference=SELLER_PHOTO,
                 shopify_cdn_url=f"https://cdn.shopify.com/s/files/1/{asset_id}.jpg")
    return photo


def stock_art():
    art = _asset(asset_id="stock")
    art["shopify_cdn_url"] = "https://cdn.shopify.com/s/files/1/stock.jpg"
    return art


def test_whatnot_gets_the_stock_image_and_never_the_scan_photo():
    card = _item(owner_id="owner-a")
    chosen = resolve_media(card, [scan_photo(), scan_photo("BACK", "scan-back"), stock_art()],
                           channel="WHATNOT", whatnot_connected=True)
    assert chosen["complete"] and chosen["publishReady"] and chosen["stockImage"] is True
    assert chosen["imageUrls"] == ["https://cdn.shopify.com/s/files/1/stock.jpg"]
    assert all(media["scope"] == "CANONICAL_CARD" for media in chosen["selectedMedia"])
    # Shopify, given the same media, would use the photo of the copy: Whatnot must not.
    assert resolve_media(card, [scan_photo(), stock_art()], channel="SHOPIFY")["selectedMedia"][0]["id"] == "scan"


def test_whatnot_is_blocked_rather_than_fall_back_to_a_scan_photo():
    card = _item(owner_id="owner-a")
    only_scans = resolve_media(card, [scan_photo(), scan_photo("BACK", "scan-back")],
                               channel="WHATNOT", whatnot_connected=True)
    assert not only_scans["complete"] and not only_scans["publishReady"] and only_scans["imageUrls"] == []
    not_hosted = stock_art()
    not_hosted["shopify_cdn_url"] = "https://cdn.example.com/stock.jpg"
    blocked = resolve_media(card, [not_hosted], channel="WHATNOT", whatnot_connected=True)
    assert not blocked["complete"] and blocked["blockers"] == ["Shopify-hosted HTTPS stock image for Whatnot"]
    # A slab (or any card that must show its own photos) cannot be listed from a stock picture.
    slab = _item(owner_id="owner-a", grading_company="PSA", grade="10")
    graded = resolve_media(slab, [scan_photo(), scan_photo("BACK", "scan-back"), stock_art()],
                           channel="WHATNOT", whatnot_connected=True)
    assert not graded["complete"] and graded["imageUrls"] == []
    # Without the adapter's explicit opt-in nothing changes: Whatnot never reads as publishable.
    preview = resolve_media(card, [stock_art()], channel="WHATNOT")
    assert preview["publishReady"] is False and "WHATNOT_CHANNEL_NOT_CONNECTED" in preview["blockers"]


def test_the_publish_path_only_ever_loads_catalogue_art():
    source = (APP / "whatnot_sales.py").read_text(encoding="utf-8")
    loader = source[source.index("async def _stock_image"):source.index("# --- Publish")]
    assert "scope='CANONICAL_CARD'" in loader and "INVENTORY_ITEM" not in loader
    assert "whatnot_connected=True" in loader
    plan = source[source.index("async def _plan"):source.index("async def _mark_link_error")]
    assert "Whatnot v1 lists raw cards only" in plan


# --------------------------------------------------------------------------- fees

def test_a_fee_is_only_taken_from_a_report_row_that_can_be_trusted():
    row = {"transaction_currency": "GBP", "quantity_sold": "1", "coupon_cost": "0.00",
           "original_item_price": "15.00", "post_coupon_price": "15.00", "commission_fee": "-1.20",
           "commission_tax": "-0.24", "processing_fee": "-0.45", "processing_fee_tax": "-0.09"}
    assert whatnot_fees.fee_from_row(row, sale_minor=1500) == (198, "")
    positive = {**row, "commission_fee": "1.20", "commission_tax": "0.24", "processing_fee": "0.45",
                "processing_fee_tax": "0.09"}
    assert whatnot_fees.fee_from_row(positive, sale_minor=1500) == (198, "")     # sign is not documented
    for bad in ({"transaction_currency": "USD"}, {"quantity_sold": "2"}, {"coupon_cost": "-1.00"},
                {"post_coupon_price": "14.00"}, {"original_item_price": "16.00"}, {"commission_fee": "n/a"},
                {"commission_fee": "0", "commission_tax": "0", "processing_fee": "0", "processing_fee_tax": "0"},
                {"commission_fee": "-15.00"}, {"processing_fee": "0.001"}):
        fee, reason = whatnot_fees.fee_from_row({**row, **bad}, sale_minor=1500)
        assert fee is None and reason, bad


def test_the_report_must_have_the_documented_columns_and_rows_match_by_order_and_sku():
    with pytest.raises(ValueError):
        whatnot_fees.parse_report("order_id,sku\n1,A\n")
    header = ",".join(sorted(whatnot_fees.REQUIRED_COLUMNS))
    assert whatnot_fees.parse_report(header + "\n") == {}
    fake = FakeWhatnot()
    fake.earnings("70", "INV-1", price="15.00")
    fake.report_rows.append({"transaction_type": "SHIPPING_CHARGE", "order_id": "70", "sku": "INV-1"})
    fake.report_rows.append({"transaction_type": "ORDER_EARNINGS", "order_id": "", "sku": "INV-1"})
    text = run(client_for(fake=fake).download_report("https://reports.test.invalid/x.csv"))
    assert list(whatnot_fees.parse_report(text)) == [("70", "INV-1")]


def test_the_same_day_always_asks_for_the_same_report():
    from datetime import datetime, timezone

    sale = datetime(2026, 12, 1, 17, 30, tzinfo=timezone.utc)
    morning = whatnot_fees.report_window(sale, datetime(2026, 12, 3, 8, 1, tzinfo=timezone.utc))
    evening = whatnot_fees.report_window(sale, datetime(2026, 12, 3, 23, 59, tzinfo=timezone.utc))
    assert morning == evening == ("2026-12-01T00:00:00.000Z", "2026-12-04T00:00:00.000Z")
    assert whatnot_fees.fee_source_key("70", "71") == "whatnot-fee:70:71"


# --------------------------------------------------------------------------- migration, grants, wiring

def migration_sql() -> str:
    return re.sub(r"--[^\n]*", "", MIGRATION.read_text(encoding="utf-8"))


def test_the_migration_is_the_newest_additive_and_inside_one_transaction():
    assert sorted(path.name for path in MIGRATIONS.glob("*.sql"))[-1] >= MIGRATION.name
    assert MIGRATION.name[:14] > "20261204090000"
    sql = migration_sql().lower()
    assert sql.strip().startswith("begin;") and sql.strip().endswith("commit;")
    for destructive in ("drop table", "truncate", "delete from", "drop column", "disable row level security",
                        "drop policy", "drop function", "drop trigger"):
        assert destructive not in sql, destructive
    # The only existing objects touched: the order source list (widened) and one eBay function (one reason added).
    assert re.findall(r"alter table tcg\.(\w+)", sql).count("orders") == 1
    assert {name for name in re.findall(r"alter table tcg\.(\w+)", sql)} == {*TABLES, "orders"}
    check = re.search(r"add constraint orders_source_check\s+check \(source in \(([^)]*)\)\)", sql).group(1)
    assert {value.strip().strip("'") for value in check.split(",")} == {"manual", "shopify", "ebay", "whatnot"}
    replaced = re.findall(r"create or replace function tcg\.(\w+)", sql)
    assert replaced == ["record_ebay_channel_result"]


@pytest.mark.parametrize("table", TABLES)
def test_new_tables_have_forced_row_security_and_no_public_access(table):
    sql = migration_sql().lower()
    assert f"alter table tcg.{table} enable row level security;" in sql
    assert f"alter table tcg.{table} force row level security;" in sql
    assert f"revoke all on table tcg.{table} from public, anon, authenticated;" in sql
    assert not re.search(rf"grant[^;]*on table tcg\.{table} to (anon|authenticated|public)", sql)
    assert not re.search(rf"grant[^;]*delete[^;]*on table tcg\.{table}", sql)


def test_the_grants_snapshot_matches_the_migration_for_the_new_tables():
    sql = migration_sql().lower()
    snapshot = json.loads(GRANTS.read_text(encoding="utf-8"))
    letters = {"select": "s", "insert": "i", "update": "u", "delete": "d"}
    for table in TABLES:
        granted = re.search(rf"grant ([a-z, ]+) on table tcg\.{table} to tcg_api;", sql).group(1)
        expected = " ".join(letters[word.strip()] for word in granted.split(","))
        if "u" in expected.split():
            expected += " ucol"
        assert snapshot[f"tcg.{table}"] == expected, table
    # Sale links are written once and never changed; webhook ids are the primary key (idempotent).
    assert snapshot["tcg.whatnot_order_item_links"] == "s i"
    assert re.search(r"create table tcg\.whatnot_webhook_events\s*\(\s*webhook_id text primary key", sql)


def test_database_functions_are_security_definer_with_a_fixed_search_path_and_private():
    sql = migration_sql().lower()
    for name in ("record_whatnot_order", "record_whatnot_channel_result", "shopify_stock_after_whatnot_sale", "whatnot_links_needing_withdrawal",
                 "record_ebay_channel_result"):
        body = sql[sql.index(f"function tcg.{name}("):]
        head = body[:body.index("$function$")]
        assert "security definer" in head and "set search_path=pg_catalog" in head, name
        assert re.search(rf"revoke all on function tcg\.{name}\([^)]*\) from public,\s*anon,\s*authenticated;", sql), name
        assert re.search(rf"grant execute on function tcg\.{name}\([^)]*\) to tcg_api;", sql), name


def test_the_order_function_takes_the_owner_from_the_link_and_refuses_what_it_does_not_manage():
    sql = migration_sql()
    function = sql[sql.index("function tcg.record_whatnot_order("):sql.index("function tcg.whatnot_listing_price(")]
    assert "v_link.owner_id" in function and "title" not in function.lower()
    assert "'CHANNEL_CONFLICT'" in function and "errcode='23514'" in function
    assert "'ORDER_ALREADY_RECORDED'" in function
    assert "'WHATNOT'" in function and "SALE_REVENUE" in function


def test_code_that_runs_for_every_channel_never_needs_the_new_tables():
    """Railway deploys code before the migration is applied: only Whatnot's own, switched-off paths
    may name the new tables or functions."""

    allowed = {"whatnot_sales.py", "whatnot_fees.py", "whatnot_client.py",
               "order_posting.py",   # _check_whatnot_link, reached only for an order whose source is WHATNOT
               "ebay_sales.py",      # the Shopify take-down's WHATNOT branch, reached only from whatnot_sales
               # Founders' read-only "Needs a printing pick" list names where a card is listed (7 Dec 2026),
               # an existence read of tcg.whatnot_inventory_links, applied in production since 4 Dec.
               "printing_pick.py",
               # Founder duplicate-row repoint (15 Dec 2026): refuses a copy with a Whatnot link, an
               # existence read of tcg.whatnot_inventory_links (applied in production since 4 Dec).
               "duplicate_row_repoint.py"}
    users = {path.name for path in APP.glob("*.py")
             if re.search(r"tcg\.(whatnot_|record_whatnot|shopify_stock_after_whatnot)", path.read_text(encoding="utf-8"))}
    assert users <= allowed, users - allowed
    posting = (APP / "order_posting.py").read_text(encoding="utf-8")
    assert "whatnot" not in posting[posting.index("SOLD_LINE_SQL ="):posting.index("FULFILMENT_COLUMNS")].lower()
    ebay = (APP / "ebay_sales.py").read_text(encoding="utf-8")
    assert ebay.count("tcg.shopify_stock_after_whatnot_sale") == 1
    assert 'async def _zero_shopify_for_ebay_sale(pool: Any, inventory_ids: list[str], *, channel: str = "EBAY")' in ebay


def test_a_whatnot_sale_uses_the_same_take_down_code_as_an_ebay_sale():
    source = (APP / "whatnot_sales.py").read_text(encoding="utf-8")
    apply = source[source.index("async def _apply_order"):source.index("async def _finish_events")]
    assert "from .ebay_sales import _zero_shopify_for_ebay_sale, withdraw_ebay_for_inventory" in apply
    assert '_zero_shopify_for_ebay_sale(pool, inventory_ids, channel="WHATNOT")' in apply
    assert 'withdraw_ebay_for_inventory(pool, inventory_ids, reason="WHATNOT_SOLD")' in apply
    assert apply.index("tcg.record_whatnot_order") < apply.index("_zero_shopify_for_ebay_sale(pool")
    # ...and nothing here talks to Shopify or eBay directly.
    for direct in ("ShopifyAdminClient", "set_inventory_quantity", "withdraw_offer", "seller_client"):
        assert direct not in source, direct


def test_sales_elsewhere_reach_whatnot_from_every_place_they_reach_ebay():
    shopify = (APP / "shopify.py").read_text(encoding="utf-8")
    assert shopify.index("await sync_ebay_after_shopify_result(") < shopify.index("await sync_whatnot_after_shopify_result(")
    assert "CROSS_CHANNEL_WHATNOT_ERROR" in shopify
    ebay = (APP / "ebay_sales.py").read_text(encoding="utf-8")
    assert 'reason="EBAY_SOLD"' in ebay and "withdraw_whatnot_after_sale_elsewhere" in ebay
    intent = (APP / "inventory_sale_intent.py").read_text(encoding="utf-8")
    assert "withdraw_whatnot_for_inventory(" in intent and 'reason="PERSONAL_COLLECTION"' in intent


def test_whatnot_orders_need_fees_and_postage_confirmed_like_every_marketplace_sale():
    for name in ("finance.py", "stripe_connect.py", "owner_portal_finance.py", "owner_fulfillment.py",
                 "order_status.py", "sale_reconciliation.py"):
        source = (APP / name).read_text(encoding="utf-8")
        assert "('SHOPIFY','EBAY')" not in source, name
        assert "('SHOPIFY','EBAY','WHATNOT')" in source, name
    from app.finance import _settlement_reconciliation_state

    state, blockers = _settlement_reconciliation_state(source="WHATNOT", fees_reconciled=False,
                                                       shipping_cost_reconciled=True)
    assert state != "VERIFIED" and blockers == ["Whatnot fees"]


def test_alerts_exist_and_a_cancelled_whatnot_sale_holds_release_and_payout():
    codes = (channel_alerts.WHATNOT_ORDER_CONFLICT, channel_alerts.WHATNOT_ORDER_NOT_RECORDED,
             channel_alerts.WHATNOT_SALE_SHOPIFY_NOT_UPDATED, channel_alerts.WHATNOT_SALE_EBAY_NOT_UPDATED,
             channel_alerts.SALE_WHATNOT_NOT_UPDATED, channel_alerts.WHATNOT_FEE_NOT_RECORDED,
             channel_alerts.WHATNOT_ORDER_CANCELLED)
    for code in codes:
        severity, title, detail, action = channel_alerts._ALERTS[code]
        assert severity in {"CRITICAL", "HIGH", "MEDIUM"} and "{reference}" in title and detail and action
    assert channel_alerts._ALERTS[channel_alerts.WHATNOT_ORDER_CONFLICT][0] == "CRITICAL"
    assert channel_alerts.WHATNOT_ORDER_CANCELLED in channel_alerts.ORDER_HOLD_CODES
    assert set(channel_alerts.EBAY_REFUND_HOLD_CODES) < set(channel_alerts.ORDER_HOLD_CODES)
    assert channel_alerts.WHATNOT_ORDER_CANCELLED in auto_payouts.PROBLEM_CODES
    assert f"a.code = '{channel_alerts.WHATNOT_ORDER_CANCELLED}'" in " ".join(auto_payouts.OPEN_PROBLEMS_SQL.split())
    release = (APP / "funds_release.py").read_text(encoding="utf-8")
    assert "ORDER_HOLD_CODES" in release and "EBAY_REFUND_HOLD_CODES" not in release


def test_routes_are_registered_and_everything_but_the_webhook_is_founder_only():
    main = (APP / "main.py").read_text(encoding="utf-8")
    assert "app.include_router(whatnot_sales_router)" in main
    assert "if whatnot_sync_enabled(settings):" in main
    open_routes = [route.path for route in whatnot_sales.router.routes
                   if not any(dependency.dependency.__name__ == "require_platform_admin_request"
                              for dependency in route.dependencies)]
    assert open_routes == ["/api/v1/whatnot/webhooks"]
    seller = (APP / "seller_channel_sync.py").read_text(encoding="utf-8")
    assert 'Literal["shopify", "ebay", "whatnot"]' in seller


def test_nothing_here_buys_a_label_cancels_an_order_or_moves_money():
    for name in ("whatnot_client.py", "whatnot_sales.py", "whatnot_fees.py"):
        source = (APP / name).read_text(encoding="utf-8").lower()
        for never in ("generate_label", "add_tracking_code", "/payouts", "stripe", "transfer("):
            assert never not in source, (name, never)
    fees = (APP / "whatnot_fees.py").read_text(encoding="utf-8")
    assert "'PLATFORM_FEE'" in fees and "'PENDING'" in fees and "pg_advisory_xact_lock" in fees
