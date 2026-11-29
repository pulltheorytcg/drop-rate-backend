"""eBay prices cover eBay's fees; postage policy and live repricing stay safe."""
from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app import ebay_oauth, ebay_sales
from app.ebay_sales import _ebay_listing_price
from app.settings import Settings


def fee_settings(**overrides):
    values = dict(
        ebay_price_markup_bps=0, ebay_fee_cover_enabled=True, ebay_fee_variable_bps=1125,
        ebay_per_order_fee_minor=30, ebay_per_order_fee_large_minor=40,
        ebay_per_order_fee_threshold_minor=1000, ebay_listing_fee_minor=30,
        ebay_standard_shipping_minor=290,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def seller_net(price, settings):
    total = price + settings.ebay_standard_shipping_minor
    per_order = (settings.ebay_per_order_fee_minor
                 if total <= settings.ebay_per_order_fee_threshold_minor
                 else settings.ebay_per_order_fee_large_minor)
    variable = Decimal(total) * settings.ebay_fee_variable_bps / 10_000
    return Decimal(price) - variable - per_order - settings.ebay_listing_fee_minor


@pytest.mark.parametrize("store", [100, 112, 199, 289, 500, 731, 999, 1000, 2167, 4999, 12_999])
def test_seller_always_nets_at_least_the_store_price_and_never_more_than_a_penny_extra(store):
    settings = fee_settings()
    price = _ebay_listing_price(store, settings)
    assert seller_net(price, settings) >= store
    assert seller_net(price - 1, settings) < store


def test_known_examples_and_the_per_order_threshold():
    settings = fee_settings()
    # £1.00 card with £2.90 postage: (100 + 30 + 30 + 11.25% of 290) / 0.8875.
    assert _ebay_listing_price(100, settings) == 218
    # Above the £10 order total the 40p per-order fee is used.
    price = _ebay_listing_price(1000, settings)
    assert price + 290 > 1000 and seller_net(price, settings) >= 1000


def test_fee_cover_can_be_switched_off_and_old_markup_still_applies():
    assert _ebay_listing_price(100, fee_settings(ebay_fee_cover_enabled=False)) == 100
    assert _ebay_listing_price(100, fee_settings(
        ebay_fee_cover_enabled=False, ebay_price_markup_bps=500)) == 105
    # A plain settings object without the new fields keeps the old behaviour.
    assert _ebay_listing_price(250, SimpleNamespace(ebay_price_markup_bps=0)) == 250
    with pytest.raises(ValueError):
        _ebay_listing_price(99, fee_settings())


def test_settings_defaults_cover_fees():
    from test_ebay_oauth import _settings
    settings = _settings()
    assert isinstance(settings, Settings)
    assert settings.ebay_fee_cover_enabled is True
    assert settings.ebay_fee_variable_bps == 1125
    assert (settings.ebay_per_order_fee_minor, settings.ebay_per_order_fee_large_minor) == (30, 40)
    assert settings.ebay_listing_fee_minor == 30


class PolicyClient:
    def __init__(self, policy):
        self.policy = policy
        self.updates = []

    async def update_fulfillment_policy(self, policy_id, body):
        self.updates.append((policy_id, body))
        self.policy = {**body, "fulfillmentPolicyId": policy_id}

    async def get_fulfillment_policy(self, policy_id):
        return self.policy


def policy(name, value="2.50", free=False):
    return {
        "fulfillmentPolicyId": "276555610012", "name": name, "marketplaceId": "EBAY_GB",
        "warnings": [],
        "shippingOptions": [{
            "optionType": "DOMESTIC", "costType": "FLAT_RATE",
            "shippingServices": [{"shippingServiceCode": "UK_RoyalMailTracked",
                                  "shippingCost": {"value": value, "currency": "GBP"},
                                  "freeShipping": free}],
        }],
    }


@pytest.mark.asyncio
async def test_postage_policy_moves_to_buyer_paid_configured_price():
    client = PolicyClient(policy(ebay_oauth.DROP_RATE_FULFILLMENT_POLICY_NAME, "2.50", free=True))
    updated = await ebay_oauth._sync_drop_rate_postage(
        client, "276555610012", client.policy, SimpleNamespace(ebay_standard_shipping_minor=290))
    assert len(client.updates) == 1
    policy_id, body = client.updates[0]
    assert policy_id == "276555610012"
    assert "fulfillmentPolicyId" not in body and "warnings" not in body
    service = updated["shippingOptions"][0]["shippingServices"][0]
    assert service["shippingCost"] == {"value": "2.90", "currency": "GBP"}
    assert service["freeShipping"] is False


@pytest.mark.asyncio
async def test_postage_policy_left_alone_when_already_right_or_not_ours():
    ours = PolicyClient(policy(ebay_oauth.DROP_RATE_FULFILLMENT_POLICY_NAME, "2.9"))
    await ebay_oauth._sync_drop_rate_postage(
        ours, "1", ours.policy, SimpleNamespace(ebay_standard_shipping_minor=290))
    other = PolicyClient(policy("Flat: UK_RoyalMailTracked £2.90", "0.00", free=True))
    await ebay_oauth._sync_drop_rate_postage(
        other, "2", other.policy, SimpleNamespace(ebay_standard_shipping_minor=290))
    assert ours.updates == [] and other.updates == []


@pytest.mark.asyncio
async def test_postage_update_that_does_not_stick_fails_loudly():
    class Stubborn(PolicyClient):
        async def update_fulfillment_policy(self, policy_id, body):
            self.updates.append((policy_id, body))
    client = Stubborn(policy(ebay_oauth.DROP_RATE_FULFILLMENT_POLICY_NAME, "2.50"))
    with pytest.raises(ebay_oauth.EbaySellApiError):
        await ebay_oauth._sync_drop_rate_postage(
            client, "1", client.policy, SimpleNamespace(ebay_standard_shipping_minor=290))


class OfferClient:
    def __init__(self, offers, stick=True):
        self.offers = offers
        self.updates = []
        self.stick = stick

    async def get_offer(self, offer_id):
        return self.offers[offer_id]

    async def update_offer(self, offer_id, body):
        self.updates.append((offer_id, body))
        if self.stick:
            self.offers[offer_id] = {**self.offers[offer_id], "pricingSummary": body["pricingSummary"]}


def live_offer(price, quantity=1, status="PUBLISHED"):
    return {"offerId": "x", "status": status, "listing": {"listingId": "L"},
            "availableQuantity": quantity, "sku": "SKU",
            "pricingSummary": {"price": {"currency": "GBP", "value": price}}}


def run_reprice(monkeypatch, rows, client, *, dry_run=False, missing=()):
    owner, actor = uuid4(), uuid4()
    writes = []

    class Connection:
        async def fetch(self, sql, *params):
            assert "l.state='LIVE'" in sql and params == (owner,)
            return rows

        async def fetchrow(self, sql, *params):
            writes.append(params)
            assert "state='LIVE'" in sql and "version=$2" in sql
            return {"id": params[0]}

        async def execute(self, sql, *params):
            writes.append(("audit", params))

    @asynccontextmanager
    async def connection(*args, **kwargs):
        yield Connection()

    async def owner_record(conn):
        return {"id": owner}

    async def effective_config(*args, **kwargs):
        return SimpleNamespace()

    async def make_client(*args, **kwargs):
        return client, SimpleNamespace()

    monkeypatch.setattr(ebay_sales, "user_connection", connection)
    monkeypatch.setattr(ebay_sales, "_owner", owner_record)
    monkeypatch.setattr(ebay_sales, "get_settings", fee_settings)
    monkeypatch.setattr(ebay_sales, "load_effective_seller_config", effective_config)
    monkeypatch.setattr(ebay_sales, "_seller_publish_missing", lambda *a, **k: list(missing))
    monkeypatch.setattr(ebay_sales, "seller_client", make_client)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=object())),
                              state=SimpleNamespace(request_id="test"))
    import asyncio
    result = asyncio.run(ebay_sales.reprice_live_ebay_listings(
        ebay_sales.EbayRepriceRequest(limit=10, dry_run=dry_run), request,
        SimpleNamespace(user_id=actor)))
    return result, writes


def link(offer_id, listed, store, version=4):
    return {"id": uuid4(), "version": version, "offer_id": offer_id, "sku": f"SKU-{offer_id}",
            "listed_price_minor": listed, "store_price_minor": store}


def test_reprice_revises_only_out_of_date_live_listings_and_keeps_ebay_quantity(monkeypatch):
    client = OfferClient({"a": live_offer("1.00"), "b": live_offer("2.18")})
    rows = [link("a", 100, 100), link("b", 218, 100)]
    result, writes = run_reprice(monkeypatch, rows, client)
    assert result["needs_change"] == 1 and result["remaining"] == 0
    assert result["revised"] == [{"sku": "SKU-a", "from_minor": 100, "to_minor": 218}]
    offer_id, body = client.updates[0]
    assert offer_id == "a" and body["pricingSummary"]["price"] == {"currency": "GBP", "value": "2.18"}
    assert body["availableQuantity"] == 1 and "offerId" not in body and "status" not in body
    assert writes[0][2] == 218


def test_reprice_dry_run_changes_nothing(monkeypatch):
    client = OfferClient({"a": live_offer("1.00")})
    result, writes = run_reprice(monkeypatch, [link("a", 100, 100)], client, dry_run=True)
    assert result["preview"] == [{"sku": "SKU-a", "from_minor": 100, "to_minor": 218}]
    assert client.updates == [] and writes == []


def test_reprice_skips_listings_eBay_no_longer_shows_as_live(monkeypatch):
    client = OfferClient({"a": live_offer("1.00", quantity=0), "b": live_offer("1.00", status="UNPUBLISHED")})
    result, writes = run_reprice(monkeypatch, [link("a", 100, 100), link("b", 100, 100)], client)
    assert len(result["skipped"]) == 2 and client.updates == [] and writes == []


def test_reprice_never_records_a_price_eBay_did_not_confirm(monkeypatch):
    client = OfferClient({"a": live_offer("1.00")}, stick=False)
    result, writes = run_reprice(monkeypatch, [link("a", 100, 100)], client)
    assert result["revised"] == [] and len(result["errors"]) == 1 and writes == []


def test_reprice_refuses_when_seller_connection_not_ready(monkeypatch):
    client = OfferClient({"a": live_offer("1.00")})
    with pytest.raises(HTTPException) as error:
        run_reprice(monkeypatch, [link("a", 100, 100)], client, missing=("eBay seller readiness",))
    assert error.value.status_code == 409 and client.updates == []


def test_revising_a_published_offer_accepts_ebays_200_with_warnings():
    # Live check 29 Nov 2026: PUT offer on a published listing returned 200
    # and the price changed on eBay; treating it as a failure left the
    # recorded price stale.
    import inspect
    from app.ebay_sell_client import EbaySellClient
    assert "expected={200, 204}" in inspect.getsource(EbaySellClient.update_offer)
