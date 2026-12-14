"""A changed price on a card that is on sale reaches Shopify in the same request.

Two layers: ``shopify_pipeline.push_listing_price_now`` against a small stateful
stand-in for the two database functions the background pass already uses, and
the seller route ``PATCH /api/v1/owner/inventory/{id}/selling-price``.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException

import app.shopify_pipeline as pipeline
from app import owner_inventory as api
from app.shopify_client import ShopifyApiError

LINK_ID = UUID("11111111-1111-1111-1111-111111111111")
SHOP_OWNER = UUID("22222222-2222-2222-2222-222222222222")
PRODUCT = "gid://shopify/Product/10"
VARIANT = "gid://shopify/ProductVariant/20"


class ShopDatabase:
    """One listing as the two SQL functions see it.

    ``tcg.shopify_price_sync_candidates`` lists the link only while it is
    published, single-copy and its recorded price differs from the saved one;
    ``tcg.finalize_shopify_price_sync`` records the price only for the exact
    versions it was given.
    """

    def __init__(self, inventory_id, *, store=1500, synced=1000, version=4, eligible=True):
        self.inventory_id = inventory_id
        self.store, self.synced, self.version = store, synced, version
        self.link_version = 7
        self.eligible = eligible
        self.finalized = []
        self.fail_candidates = False

    def candidates(self):
        if not self.eligible or self.store == self.synced:
            return []
        return [{
            "link_id": str(LINK_ID), "link_version": self.link_version, "owner_id": str(SHOP_OWNER),
            "shopify_product_gid": PRODUCT, "shopify_variant_gid": VARIANT,
            "synced_price_minor": self.synced, "inventory_id": str(self.inventory_id),
            "inventory_version": self.version, "inventory_code": "INV-ONE",
            "store_price_minor": self.store,
        }]

    async def fetchval(self, sql, *args):
        if "shopify_price_sync_candidates" in sql:
            if self.fail_candidates:
                raise ConnectionError("database unavailable")
            return self.candidates()
        if "finalize_shopify_price_sync" in sql:
            link_id, owner_id, link_version, inventory_id, inventory_version, target, _request = args
            if (link_id, owner_id, inventory_id) != (LINK_ID, SHOP_OWNER, self.inventory_id) \
                    or link_version != self.link_version or inventory_version != self.version \
                    or target != self.store:
                return {"status": "RETRY_REQUIRED", "reason": "STATE_CHANGED"}
            self.finalized.append(target)
            self.synced, self.link_version = target, self.link_version + 1
            return {"status": "SYNCED", "synced_price_minor": target, "link_version": self.link_version}
        raise AssertionError(sql)

    def acquire(self):
        database = self

        class Acquire:
            async def __aenter__(self):
                return database

            async def __aexit__(self, *exc):
                return False

        return Acquire()


class Shop:
    def __init__(self, *, error=None, delay=0.0, echo=None):
        self.error, self.delay, self.echo = error, delay, echo
        self.writes = []

    async def update_variant_price(self, *, product_id, variant_id, price):
        self.writes.append((product_id, variant_id, price))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        return {"id": variant_id, "price": self.echo or price}


@pytest.fixture(autouse=True)
def nothing_in_flight():
    pipeline._PRICE_PUSH_IN_FLIGHT.clear()
    yield
    assert not pipeline._PRICE_PUSH_IN_FLIGHT, "a listing was left marked as being written"


async def push(database, shop, **overrides):
    arguments = {"inventory_id": database.inventory_id, "inventory_version": database.version,
                 "price_minor": database.store, "request_id": "test", "client": shop}
    arguments.update(overrides)
    return await pipeline.push_listing_price_now(database, **arguments)


@pytest.mark.asyncio
async def test_price_is_written_read_back_and_recorded_once():
    database, shop = ShopDatabase(uuid4()), Shop()
    assert await push(database, shop) == "UPDATED"
    assert shop.writes == [(PRODUCT, VARIANT, "15.00")]
    assert database.finalized == [1500] and database.synced == 1500


@pytest.mark.asyncio
async def test_background_pass_afterwards_writes_nothing():
    database, shop = ShopDatabase(uuid4()), Shop()
    assert await push(database, shop) == "UPDATED"
    later = await pipeline.reconcile_shopify_product_prices(database, client=shop, request_id="pass")
    assert later["candidate_count"] == 0 and len(shop.writes) == 1
    # A retry of the same push (double tap, client retry) is also a no-op.
    assert await push(database, shop) == "NOT_CANDIDATE" and len(shop.writes) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [
    ShopifyApiError("throttled", retryable=True), ShopifyApiError("rejected"), RuntimeError("boom")])
async def test_shopify_failure_is_pending_and_the_pass_retries_once(error):
    database = ShopDatabase(uuid4())
    assert await push(database, Shop(error=error)) == "PENDING"
    assert database.finalized == [] and database.synced == 1000 and database.store == 1500
    working = Shop()
    later = await pipeline.reconcile_shopify_product_prices(database, client=working, request_id="pass")
    assert later["synced_count"] == 1 and working.writes == [(PRODUCT, VARIANT, "15.00")]


@pytest.mark.asyncio
async def test_slow_shopify_does_not_hold_the_seller():
    database, shop = ShopDatabase(uuid4()), Shop(delay=5)
    started = asyncio.get_running_loop().time()
    assert await push(database, shop, timeout_seconds=0.05) == "PENDING"
    assert asyncio.get_running_loop().time() - started < 1
    assert database.finalized == [] and database.synced == 1000
    assert pipeline.PRICE_PUSH_TIMEOUT_SECONDS <= 5


@pytest.mark.asyncio
async def test_wrong_price_read_back_is_not_recorded():
    database = ShopDatabase(uuid4())
    assert await push(database, Shop(echo="10.00")) == "PENDING"
    assert database.finalized == []


@pytest.mark.asyncio
async def test_listing_the_pass_may_not_price_is_never_written():
    # Not published yet, shared with other copies, held for a buyer, or a test link.
    database, shop = ShopDatabase(uuid4(), eligible=False), Shop()
    assert await push(database, shop) == "NOT_CANDIDATE" and shop.writes == []


@pytest.mark.asyncio
async def test_another_sellers_listing_is_never_written():
    database, shop = ShopDatabase(uuid4()), Shop()
    assert await push(database, shop, inventory_id=uuid4()) == "NOT_CANDIDATE"
    assert shop.writes == [] and database.finalized == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stale", [{"inventory_version": 3}, {"price_minor": 1400}])
async def test_a_price_changed_again_is_left_to_the_later_change(stale):
    database, shop = ShopDatabase(uuid4()), Shop()
    assert await push(database, shop, **stale) == "PENDING" and shop.writes == []


@pytest.mark.asyncio
async def test_state_changed_while_shopify_was_updating_is_pending():
    database = ShopDatabase(uuid4())

    class ChangingShop(Shop):
        async def update_variant_price(self, **arguments):
            database.version += 1       # e.g. Stop selling landed meanwhile
            return await super().update_variant_price(**arguments)

    assert await push(database, ChangingShop(), inventory_version=4) == "PENDING"
    assert database.finalized == []


@pytest.mark.asyncio
async def test_pass_and_push_never_write_one_listing_together():
    database, shop = ShopDatabase(uuid4()), Shop()
    pipeline._PRICE_PUSH_IN_FLIGHT.add(str(LINK_ID))      # the other one is mid-write
    try:
        assert await push(database, shop) == "PENDING"
        skipped = await pipeline.reconcile_shopify_product_prices(database, client=shop, request_id="pass")
        assert skipped["results"] == [] and skipped["failed_count"] == 0
        assert shop.writes == []
    finally:
        pipeline._PRICE_PUSH_IN_FLIGHT.discard(str(LINK_ID))


@pytest.mark.asyncio
async def test_database_or_configuration_failure_never_raises(monkeypatch):
    database = ShopDatabase(uuid4())
    database.fail_candidates = True
    assert await push(database, Shop()) == "NOT_CANDIDATE"
    database.fail_candidates = False

    def unconfigured():
        raise HTTPException(409, "Shopify is not configured")

    monkeypatch.setattr(pipeline, "_client", unconfigured)
    assert await push(database, None) == "PENDING" and database.synced == 1000


# --- the seller route -------------------------------------------------------

ON = SimpleNamespace(shopify_publish_enabled=True, shopify_seller_sync_enabled=True,
                     shopify_auto_sync_enabled=True)
OLD_MESSAGE = "Selling price saved. Approved For Sale stock will sync automatically."


@pytest.fixture
def seller(monkeypatch):
    owner, item_id = uuid4(), uuid4()
    state = {"item": {"id": item_id, "owner_id": owner, "catalogue_id": uuid4(), "version": 3,
                      "inventory_code": "INV-ONE", "status": "APPROVED", "sale_intent": "FOR_SALE",
                      "store_price_minor": 1000, "source_record": {}},
             "link": None, "events": [], "pushes": [], "outcome": "UPDATED"}

    class Connection:
        async def fetchrow(self, sql, *args):
            if "select * from tcg.inventory_items" in sql:
                assert "owner_id=$2" in sql and "for update" in sql
                return deepcopy(state["item"]) if args[:2] == (item_id, owner) else None
            if "update tcg.inventory_items" in sql:
                assert "owner_id=$2 and version=$3" in sql and args[1] == owner
                state["item"].update(store_price_minor=args[3], status=args[4], sale_intent=args[5],
                                     version=args[2] + 1)
                state["events"].append("saved")
                return {key: state["item"][key] for key in
                        ("id", "inventory_code", "status", "sale_intent", "version", "store_price_minor")}
            if "from tcg.shopify_inventory_links" in sql:
                assert "order_items" not in sql and "for update" not in sql
                assert args == (item_id, owner)
                return state["link"]
            raise AssertionError(sql)

    @asynccontextmanager
    async def connection(*args):
        before = deepcopy(state["item"])
        try:
            yield Connection()
        except Exception:
            state["item"] = before
            raise
        else:
            state["events"].append("committed")

    async def fake_push(pool, **arguments):
        state["events"].append("pushed")
        state["pushes"].append(arguments)
        return state["outcome"]

    monkeypatch.setattr(api, "user_connection", connection)
    monkeypatch.setattr(api, "push_listing_price_now", fake_push)
    monkeypatch.setattr(api, "request_shopify_sync", lambda request: state["events"].append("woken"))
    monkeypatch.setattr(api, "get_settings", lambda: state.get("settings", ON))
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=object())),
                              state=SimpleNamespace(request_id="fixture"))

    async def change(price=1500, *, version=3, inventory_id=item_id):
        return await api.selling_price(inventory_id, api.SellingPrice(version=version, store_price_minor=price),
                                       request, SimpleNamespace(user_id=uuid4()), {"owner_id": owner})

    return SimpleNamespace(state=state, change=change, id=item_id, request=request, owner=owner)


@pytest.mark.asyncio
async def test_route_sends_the_saved_price_to_the_shop_in_the_same_request(seller):
    result = await seller.change(1500)
    assert result["shop_price"] == "UPDATED"
    assert result["message"] == "Price saved. The shop shows the new price now."
    assert result["item"]["store_price_minor"] == 1500
    # Saved and committed first, then the shop, then the background pass is woken.
    assert seller.state["events"] == ["saved", "committed", "pushed", "woken"]
    assert seller.state["pushes"] == [{"inventory_id": seller.id, "inventory_version": 4,
                                       "price_minor": 1500, "request_id": "fixture"}]


@pytest.mark.asyncio
async def test_route_end_to_end_with_the_real_push(seller, monkeypatch):
    database, shop = ShopDatabase(seller.id, store=1500, synced=1000, version=4), Shop()
    seller.request.app.state.db_pool = database
    monkeypatch.setattr(api, "push_listing_price_now", pipeline.push_listing_price_now)
    monkeypatch.setattr(pipeline, "_client", lambda: shop)
    result = await seller.change(1500)
    assert result["shop_price"] == "UPDATED" and shop.writes == [(PRODUCT, VARIANT, "15.00")]
    assert database.synced == 1500


@pytest.mark.asyncio
@pytest.mark.parametrize("switch", ["shopify_publish_enabled", "shopify_seller_sync_enabled",
                                    "shopify_auto_sync_enabled"])
async def test_any_switch_off_behaves_exactly_as_before(seller, switch):
    seller.state["settings"] = SimpleNamespace(**{**vars(ON), switch: False})
    result = await seller.change(1500)
    assert result == {"item": {"id": str(seller.id), "inventory_code": "INV-ONE", "status": "APPROVED",
                               "sale_intent": "FOR_SALE", "version": 4, "store_price_minor": 1500},
                      "message": OLD_MESSAGE}
    assert seller.state["pushes"] == [] and seller.state["events"] == ["saved", "committed", "woken"]


@pytest.mark.asyncio
async def test_settings_without_the_new_switch_stay_off(seller):
    # tests/owner_inventory_postgres.py passes settings that predate the automatic-pass check.
    seller.state["settings"] = SimpleNamespace(shopify_publish_enabled=True, shopify_seller_sync_enabled=True)
    assert "shop_price" not in await seller.change(1500) and seller.state["pushes"] == []


@pytest.mark.asyncio
async def test_shopify_failure_keeps_the_price_and_says_so_honestly(seller):
    seller.state["outcome"] = "PENDING"
    result = await seller.change(1500)
    assert result["shop_price"] == "PENDING"
    assert result["message"] == "Price saved. The shop will show it within a few minutes."
    assert seller.state["item"]["store_price_minor"] == 1500 and seller.state["item"]["version"] == 4
    assert seller.state["events"][-1] == "woken"       # the background pass retries


@pytest.mark.asyncio
async def test_real_shopify_failure_through_the_route(seller, monkeypatch):
    database = ShopDatabase(seller.id, store=1500, synced=1000, version=4)
    seller.request.app.state.db_pool = database
    monkeypatch.setattr(api, "push_listing_price_now", pipeline.push_listing_price_now)
    monkeypatch.setattr(pipeline, "_client", lambda: Shop(error=ShopifyApiError("throttled", retryable=True)))
    result = await seller.change(1500)
    assert result["shop_price"] == "PENDING" and "within a few minutes" in result["message"]
    assert seller.state["item"]["store_price_minor"] == 1500 and database.synced == 1000


@pytest.mark.asyncio
async def test_wrong_owner_is_refused_before_anything_is_sent(seller):
    with pytest.raises(HTTPException) as error:
        await seller.change(1500, inventory_id=uuid4())
    assert error.value.status_code == 404
    assert seller.state["events"] == [] and seller.state["item"]["store_price_minor"] == 1000


@pytest.mark.asyncio
async def test_stale_version_is_refused_before_anything_is_sent(seller):
    with pytest.raises(HTTPException) as error:
        await seller.change(1500, version=2)
    assert error.value.status_code == 409 and seller.state["events"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("before", [{"status": "DRAFT"}, {"status": "INSPECTION"},
                                    {"sale_intent": "PERSONAL_COLLECTION"}])
async def test_a_card_that_is_not_on_sale_is_only_saved(seller, before):
    seller.state["item"].update(before)
    result = await seller.change(1500)
    assert "shop_price" not in result and result["message"] == OLD_MESSAGE
    assert seller.state["pushes"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("link,shop_price,message", [
    (None, None, OLD_MESSAGE),                                              # not listed yet
    ({"sync_state": "DRAFT", "synced_price_minor": 1000}, None, OLD_MESSAGE),
    ({"sync_state": "PUBLISHED", "synced_price_minor": 1500}, "UPDATED",    # the pass got there first
     "Price saved. The shop shows the new price now."),
    ({"sync_state": "PUBLISHED", "synced_price_minor": 1000}, "NOT_UPDATED",  # shared listing, or held for a buyer
     "Price saved. The shop still shows the old price."),
])
async def test_nothing_sent_reports_what_the_shop_was_last_given(seller, link, shop_price, message):
    seller.state["outcome"] = "NOT_CANDIDATE"
    seller.state["link"] = link
    result = await seller.change(1500)
    assert result.get("shop_price") == shop_price and result["message"] == message
    assert seller.state["item"]["store_price_minor"] == 1500


def test_no_new_sql_touches_order_items_and_no_second_shopify_client():
    import inspect

    source = inspect.getsource(api._send_saved_price_to_shop) + inspect.getsource(pipeline.push_listing_price_now)
    assert "order_items" not in source and "for update" not in source.lower()
    assert "httpx" not in source and "graphql" not in source.lower()
    # One write path: the pass and the push both go through the same step.
    assert inspect.getsource(pipeline.reconcile_shopify_product_prices).count("_push_candidate_price(") == 1
    assert inspect.getsource(pipeline.push_listing_price_now).count("_push_candidate_price(") == 1
