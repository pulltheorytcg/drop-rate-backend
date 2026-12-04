"""Whatnot's Shopify sales channel (owner connected the app on 4 Dec 2026)."""
import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app import channel_alerts
from app import shopify_whatnot_channel as channel
from app.shopify_client import ShopifyApiError

ROOT = Path(__file__).resolve().parents[1]
WHATNOT = "gid://shopify/Publication/355266855259"
STORE = "gid://shopify/Publication/111"
P1, P2, P3 = (f"gid://shopify/Product/{n}" for n in (1, 2, 3))


class FakeShopify:
    def __init__(self, on=(), *, fail_publish=False, never_sticks=False, products=None, pages=None):
        self.on = set(on)
        self.fail_publish, self.never_sticks = fail_publish, never_sticks
        self.products = products or {}
        self.pages = pages or []
        self.calls = []

    async def product_published_on_publication(self, *, product_id, publication_id):
        self.calls.append(("check", product_id, publication_id))
        return product_id in self.on

    async def publish_product(self, *, product_id, publication_id):
        self.calls.append(("publish", product_id, publication_id))
        if self.fail_publish:
            raise ShopifyApiError("Shopify rejected product publication")
        if not self.never_sticks:
            self.on.add(product_id)

    async def graphql(self, *, query, variables=None):
        self.calls.append(("graphql", variables))
        if "DropRateWhatnotChannelReport" in query:
            return self.pages.pop(0)
        product = self.products.get(variables["id"])
        return {"product": None if product is None else {**product, "onWhatnot": variables["id"] in self.on}}


@pytest.fixture(autouse=True)
def alerts(monkeypatch):
    raised, cleared = [], []

    async def raise_alert(pool, code, reference, *, metadata=None):
        raised.append((code, reference, metadata))
        return True

    async def clear_alert(pool, code, reference):
        cleared.append((code, reference))

    monkeypatch.setattr(channel, "raise_channel_alert", raise_alert)
    monkeypatch.setattr(channel, "clear_channel_alert", clear_alert)
    monkeypatch.setattr(channel, "_alert_pool", object())
    return SimpleNamespace(raised=raised, cleared=cleared)


def settings(value=WHATNOT):
    return SimpleNamespace(shopify_whatnot_publication_id=value, shopify_publication_gid=STORE)


def sync(shopify, value=WHATNOT):
    return asyncio.run(channel.sync_whatnot_channel(shopify, settings=settings(value), product_id=P1))


def test_unset_changes_nothing():
    shopify = FakeShopify()
    assert sync(shopify, None) == {"status": "NOT_CONFIGURED"}
    assert sync(shopify, "  ") == {"status": "NOT_CONFIGURED"}
    assert shopify.calls == []
    from app.settings import Settings
    assert Settings.__dataclass_fields__["shopify_whatnot_publication_id"].default is None
    assert 'shopify_whatnot_publication_id=_optional("TCG_SHOPIFY_WHATNOT_PUBLICATION_ID")' in (
        ROOT / "backend/app/settings.py").read_text(encoding="utf8")


def test_happy_path_publishes_and_reads_back(alerts):
    shopify = FakeShopify()
    assert sync(shopify) == {"status": "OFFERED_ON_WHATNOT"}
    assert [c[0] for c in shopify.calls] == ["check", "publish", "check"]
    assert all(c[2] == WHATNOT for c in shopify.calls)
    assert alerts.cleared == [(channel.WHATNOT_PUBLICATION_FAILED, P1)] and alerts.raised == []


def test_retry_is_idempotent(alerts):
    shopify = FakeShopify(on={P1})
    assert sync(shopify) == {"status": "ALREADY_ON_WHATNOT"}
    assert [c[0] for c in shopify.calls] == ["check"], "never published twice"


def test_provider_failure_never_raises_and_alerts_the_founder(alerts):
    shopify = FakeShopify(fail_publish=True)
    result = sync(shopify)
    assert result == {"status": "ERROR", "reason": "SHOPIFY_SHOPIFYAPIERROR"}
    assert alerts.raised == [(channel.WHATNOT_PUBLICATION_FAILED, P1, {"reason": "SHOPIFY_SHOPIFYAPIERROR"})]


def test_a_publish_that_does_not_stick_is_an_error(alerts):
    result = sync(FakeShopify(never_sticks=True))
    assert result == {"status": "ERROR", "reason": "NOT_ON_CHANNEL_AFTER_PUBLISH"}
    assert alerts.raised[0][2] == {"reason": "NOT_ON_CHANNEL_AFTER_PUBLISH"}


def test_a_malformed_setting_fails_closed_with_our_reason(alerts):
    shopify = FakeShopify()
    assert sync(shopify, "355266855259") == {"status": "ERROR", "reason": "INVALID_PUBLICATION_ID"}
    assert shopify.calls == [] and alerts.raised[0][2] == {"reason": "INVALID_PUBLICATION_ID"}


def test_without_a_pool_the_failure_is_still_logged(monkeypatch, caplog):
    monkeypatch.setattr(channel, "_alert_pool", None)
    assert sync(FakeShopify(fail_publish=True))["status"] == "ERROR"
    assert any("WHATNOT_PUBLICATION_FAILED" in r.getMessage() for r in caplog.records)


def test_the_alert_code_is_a_founder_channel_alert():
    severity, title, detail, action = channel_alerts._ALERTS[channel_alerts.WHATNOT_PUBLICATION_FAILED]
    assert severity == "MEDIUM" and "{reference}" in title and "not changed" in detail


def test_the_publisher_never_undoes_the_shop_listing_for_whatnot():
    source = (ROOT / "backend/app/shopify_pipeline.py").read_text(encoding="utf8")
    whatnot = source.index("else await sync_whatnot_channel(shopify, settings=settings, product_id=product_id)")
    # It runs after the listing is marked published and the shop is verified ...
    assert source.index("select tcg.mark_shopify_inventory_published(") < whatnot
    # ... skips test items, and nothing after it sets the product back to DRAFT.
    assert '{"status": "SKIPPED_TEST_ITEM"}\n            if test_mode\n            else await sync_whatnot_channel' in source
    tail = source[whatnot:source.index("return jsonable_encoder({", whatnot)]
    assert 'status="DRAFT"' not in tail
    assert '"whatnot_channel": whatnot_channel' in source
    # A relisted (pooled) or joined card is offered on Whatnot too.
    assert source.count("await sync_whatnot_channel(") == 3
    pooling = (ROOT / "backend/app/shopify_pooling.py").read_text(encoding="utf8")
    assert '"whatnot_channel": await sync_whatnot_channel(' in pooling


def page(nodes, more=False, cursor=None):
    return {"products": {"pageInfo": {"hasNextPage": more, "endCursor": cursor}, "nodes": nodes}}


def node(pid, *, status="ACTIVE", store=True, whatnot=False, title="Card"):
    return {"id": pid, "title": title, "status": status, "onStore": store, "onWhatnot": whatnot}


def test_dry_run_lists_only_live_shop_products_missing_from_whatnot():
    shopify = FakeShopify(pages=[page([node(P1), node(P2, whatnot=True)], True, "c1"),
                                 page([node(P3, store=False), node("gid://shopify/Product/4", status="DRAFT")])])
    found = asyncio.run(channel.missing_products(shopify, store_publication_id=STORE, whatnot_publication_id=WHATNOT))
    assert found == {"live_products": 2, "missing": [{"product_gid": P1, "title": "Card"}], "complete": True}
    assert not any(c[0] == "publish" for c in shopify.calls), "a dry run writes nothing"
    assert shopify.calls[1][1]["after"] == "c1"


def test_dry_run_refuses_invalid_provider_data():
    with pytest.raises(ShopifyApiError):
        asyncio.run(channel.missing_products(FakeShopify(pages=[page([{"id": "not-a-gid"}])]),
                                             store_publication_id=STORE, whatnot_publication_id=WHATNOT))
    with pytest.raises(ShopifyApiError):
        asyncio.run(channel.missing_products(FakeShopify(pages=[{"products": None}]),
                                             store_publication_id=STORE, whatnot_publication_id=WHATNOT))


def test_apply_touches_only_named_live_products_and_reports_each(alerts):
    products = {P1: {"id": P1, "status": "ACTIVE", "onStore": True},
                P2: {"id": P2, "status": "ARCHIVED", "onStore": True},
                P3: {"id": P3, "status": "ACTIVE", "onStore": True}}
    shopify = FakeShopify(on={P3}, products=products)
    report = asyncio.run(channel.apply_backfill(shopify, product_ids=[P1, P2, P3, "gid://shopify/Product/9"],
                                                store_publication_id=STORE, whatnot_publication_id=WHATNOT))
    assert [r["status"] for r in report["results"]] == [
        "OFFERED_ON_WHATNOT", "SKIPPED_NOT_LIVE", "ALREADY_ON_WHATNOT", "SKIPPED_NOT_FOUND"]
    assert [c for c in shopify.calls if c[0] == "publish"] == [("publish", P1, WHATNOT)]


def test_apply_partial_failure_carries_on_and_the_time_budget_stops_cleanly(monkeypatch):
    products = {P1: {"id": P1, "status": "ACTIVE", "onStore": True}, P2: {"id": P2, "status": "ACTIVE", "onStore": True}}
    shopify = FakeShopify(products=products, fail_publish=True)
    report = asyncio.run(channel.apply_backfill(shopify, product_ids=[P1, P2], store_publication_id=STORE,
                                                whatnot_publication_id=WHATNOT))
    assert report["counts"] == {"ERROR": 2}
    ticks = iter([0.0, 0.0, 999.0, 999.0])
    monkeypatch.setattr(channel, "clock", lambda: next(ticks))
    shopify = FakeShopify(products=products)
    report = asyncio.run(channel.apply_backfill(shopify, product_ids=[P1, P2], store_publication_id=STORE,
                                                whatnot_publication_id=WHATNOT))
    assert [r["status"] for r in report["results"]] == ["OFFERED_ON_WHATNOT", "NOT_REACHED"]


def test_apply_needs_the_confirmation_word_and_a_bounded_named_batch():
    with pytest.raises(ValidationError):
        channel.WhatnotChannelApply(confirm="YES", product_ids=[P1])
    with pytest.raises(ValidationError):
        channel.WhatnotChannelApply(confirm="PUBLISH_TO_WHATNOT", product_ids=[])
    with pytest.raises(ValidationError):
        channel.WhatnotChannelApply(confirm="PUBLISH_TO_WHATNOT", product_ids=[P1] * 51)
    with pytest.raises(ValidationError):
        channel.WhatnotChannelApply(confirm="PUBLISH_TO_WHATNOT", product_ids=[P1], extra=True)


def test_routes_are_founder_only_and_registered():
    from app.access_control import require_platform_admin_request
    assert any(dep.dependency is require_platform_admin_request for dep in channel.router.dependencies)
    paths = {route.path for route in channel.router.routes}
    assert paths == {"/api/v1/founder/shopify/whatnot-channel/report", "/api/v1/founder/shopify/whatnot-channel/apply"}
    main = (ROOT / "backend/app/main.py").read_text(encoding="utf8")
    assert "app.include_router(shopify_whatnot_channel_router)" in main
    assert "use_whatnot_alert_pool(app.state.db_pool)" in main
