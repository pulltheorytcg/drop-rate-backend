"""Pooled listings carry their copies' agreed Store Price to Shopify (shopify_pool_prices).

A stand-in for the two SQL functions (tcg.shopify_pool_price_plan, tcg.record_shopify_pool_price,
proved against PostgreSQL in tests/shopify_pool_price_postgres.py) and a stand-in Shopify.
All figures are invented.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy

import pytest

from app import shopify_pool_prices as pp
from app.shopify_client import ShopifyApiError

KEY_A, KEY_B, KEY_C = "shopify-pool:a", "shopify-pool:b", "shopify-pool:c"


def member(n, price, synced, owner="o1", owner_type="FOUNDER"):
    return {"link_id": f"l{n}", "link_version": 3, "inventory_id": f"i{n}", "inventory_version": 5,
            "inventory_code": f"INV-{n}", "owner_id": owner, "owner_type": owner_type, "owner_name": "x",
            "store_price_minor": price, "synced_price_minor": synced, "allocation_priority": n, "reserved": False}


def listing(key, status, target, recorded, members, variant=None):
    return {"listing_key": key, "shopify_product_gid": f"gid://shopify/Product/{key[-1]}",
            "shopify_variant_gid": variant or f"gid://shopify/ProductVariant/{key[-1]}",
            "copies": len(members), "owners": len({m["owner_id"] for m in members}),
            "recorded_price_minor": recorded, "target_price_minor": target, "status": status,
            "members": members}


class Db:
    def __init__(self, listings):
        self.listings = {item["listing_key"]: item for item in listings}
        self.recorded = []
        self.before_write = None  # called on the second plan read (the re-check)
        self.plan_reads = 0

    def fetchval_sync(self, sql, *args):
        if "shopify_pool_price_plan" in sql:
            self.plan_reads += 1
            keys = args[0]
            if keys is not None and len(keys) == 1 and self.before_write:
                self.before_write(self)
            rows = [deepcopy(v) for k, v in sorted(self.listings.items()) if keys is None or k in keys]
            return rows
        if "record_shopify_pool_price" in sql:
            key, variant, members, written, _request = args
            self.recorded.append((key, variant, written))
            item = self.listings[key]
            same = [(m["link_id"], m["link_version"]) for m in members] == \
                   [(m["link_id"], m["link_version"]) for m in item["members"]]
            ok = same and all(m["store_price_minor"] == written for m in item["members"])
            for m in item["members"]:
                m["synced_price_minor"] = written
            item["recorded_price_minor"] = written
            item["status"] = "IN_STEP" if ok else item["status"]
            return {"status": "SYNCED" if ok else "RECORDED", "synced_price_minor": written}
        raise AssertionError(sql)

    @asynccontextmanager
    async def acquire(self):
        db = self

        class Conn:
            async def fetchval(self, sql, *args):
                return db.fetchval_sync(sql, *args)
        yield Conn()


class Shop:
    def __init__(self, prices=None):
        self.prices = dict(prices or {})
        self.writes = []
        self.fail = False
        self.echo_price = None
        self.echo_id = None

    async def update_variant_price(self, *, product_id, variant_id, price):
        if self.fail:
            raise ShopifyApiError("throttled", retryable=True)
        self.writes.append((variant_id, price))
        self.prices[variant_id] = pp._minor(price)
        return {"id": self.echo_id or variant_id, "price": self.echo_price or price}

    async def graphql(self, *, query, variables):
        assert "DropRatePoolPrices" in query
        return {"nodes": [{"id": gid, "price": pp._money(self.prices[gid])}
                          for gid in variables["ids"] if gid in self.prices]}


def run(coro):
    return asyncio.run(coro)


def ready_pool(key=KEY_A, price=410, synced=100, copies=3):
    return listing(key, "READY", price, synced, [member(n, price, synced) for n in range(copies)])


def test_ready_pool_gets_the_agreed_price_once_and_every_copy_records_it():
    db, shop = Db([ready_pool()]), Shop()
    out = run(pp.sync_pool_prices(db, shop))
    assert shop.writes == [("gid://shopify/ProductVariant/a", "4.10")]
    assert out["counts"]["synced"] == 1 and out["results"][0]["to_minor"] == 410
    assert db.recorded == [(KEY_A, "gid://shopify/ProductVariant/a", 410)]
    # Idempotent: a second pass finds it in step and writes nothing.
    again = run(pp.sync_pool_prices(db, shop))
    assert again["counts"]["ready"] == 0 and len(shop.writes) == 1


def test_held_pools_are_never_written_and_are_reported():
    disagree = listing(KEY_B, "HELD_PRICES_DISAGREE", None, 100,
                       [member(1, 300, 100), member(2, 500, 100, owner="c1", owner_type="CONSIGNOR")])
    not_for_sale = listing(KEY_C, "HELD_NOT_FOR_SALE", None, 100, [member(3, 300, 100)])
    db, shop = Db([disagree, not_for_sale]), Shop()
    out = run(pp.sync_pool_prices(db, shop))
    assert shop.writes == [] and db.recorded == []
    assert {h["status"] for h in out["held"]} == {"HELD_PRICES_DISAGREE", "HELD_NOT_FOR_SALE"}
    held = next(h for h in out["held"] if h["listing_key"] == KEY_B)
    assert held["reason"] == "the copies have different selling prices"
    assert {o["owner_type"] for o in held["owners"]} == {"FOUNDER", "CONSIGNOR"}


def test_waiting_for_checkout_is_not_written():
    item = ready_pool()
    item["status"] = "WAIT_RESERVED"
    db, shop = Db([item]), Shop()
    out = run(pp.sync_pool_prices(db, shop))
    assert shop.writes == [] and out["counts"]["ready"] == 0


@pytest.mark.parametrize("change", ["price", "version", "status", "gone"])
def test_a_pool_that_changed_before_the_write_is_left_for_the_next_pass(change):
    db, shop = Db([ready_pool()]), Shop()

    def mutate(d):
        item = d.listings[KEY_A]
        if change == "price":
            item["target_price_minor"] = 400
        elif change == "version":
            item["members"][1]["inventory_version"] += 1
        elif change == "status":
            item["status"] = "HELD_PRICES_DISAGREE"
        else:
            d.listings.pop(KEY_A)
    db.before_write = mutate
    out = run(pp.sync_pool_prices(db, shop))
    assert shop.writes == [] and db.recorded == []
    assert out["results"] == [{"listing_key": KEY_A, "status": "SUPERSEDED"}]


def test_shopify_failure_records_nothing_and_counts_as_failed():
    db, shop = Db([ready_pool()]), Shop()
    shop.fail = True
    out = run(pp.sync_pool_prices(db, shop))
    assert db.recorded == [] and out["counts"]["failed"] == 1
    assert out["results"][0]["status"] == "SHOPIFY_ERROR"


def test_wrong_variant_echo_is_a_mismatch_and_not_recorded():
    db, shop = Db([ready_pool()]), Shop()
    shop.echo_id = "gid://shopify/ProductVariant/other"
    out = run(pp.sync_pool_prices(db, shop))
    assert db.recorded == [] and out["results"][0]["status"] == "SHOPIFY_MISMATCH"


def test_read_back_that_differs_is_recorded_truthfully_and_flagged():
    db, shop = Db([ready_pool()]), Shop()
    shop.echo_price = "3.00"
    out = run(pp.sync_pool_prices(db, shop))
    assert db.recorded == [(KEY_A, "gid://shopify/ProductVariant/a", 300)]
    assert out["results"][0]["status"] == "SHOPIFY_MISMATCH" and out["counts"]["failed"] == 1


def test_only_named_listings_are_applied():
    db, shop = Db([ready_pool(KEY_A), ready_pool(KEY_B, price=330, synced=120)]), Shop()
    out = run(pp.sync_pool_prices(db, shop, listing_keys=[KEY_B]))
    assert shop.writes == [("gid://shopify/ProductVariant/b", "3.30")]
    assert out["counts"]["pooled_listings"] == 1


def test_dry_run_lists_changes_held_and_drift_without_writing():
    in_step = listing(KEY_C, "IN_STEP", 100, 100, [member(9, 100, 100)])
    held = listing(KEY_B, "HELD_PRICES_DISAGREE", None, 100, [member(1, 300, 100), member(2, 500, 100)])
    db = Db([ready_pool(), held, in_step])
    shop = Shop({"gid://shopify/ProductVariant/a": 100, "gid://shopify/ProductVariant/b": 100,
                 "gid://shopify/ProductVariant/c": 150})
    out = run(pp.dry_run(db, shop))
    assert shop.writes == [] and db.recorded == []
    assert [r["listing_key"] for r in out["would_change"]] == [KEY_A]
    change = out["would_change"][0]
    assert (change["shopify_price_minor"], change["target_price_minor"]) == (100, 410)
    assert [r["listing_key"] for r in out["held"]] == [KEY_B]
    assert [r["listing_key"] for r in out["shopify_differs_from_record"]] == [KEY_C]


def test_switch_is_off_by_default_and_the_step_never_raises(monkeypatch):
    monkeypatch.delenv(pp.SWITCH, raising=False)
    calls = []
    assert run(pp.automatic_step(Db([ready_pool()]), lambda: calls.append(1))) is None
    assert calls == []
    monkeypatch.setenv(pp.SWITCH, "true")

    def broken():
        raise RuntimeError("Shopify is not configured")
    assert run(pp.automatic_step(Db([ready_pool()]), broken)) == {"failed_type": "RuntimeError"}
    db, shop = Db([ready_pool()]), Shop()
    counts = run(pp.automatic_step(db, lambda: shop))
    assert counts["synced"] == 1


def test_routes_are_founder_only_and_registered():
    source = open(pp.__file__.replace("shopify_pool_prices.py", "main.py"), encoding="utf-8").read()
    assert "app.include_router(shopify_pool_prices_router)" in source
    paths = {route.path for route in pp.router.routes}
    assert {"/api/v1/founder/pool-prices/report", "/api/v1/founder/pool-prices/apply"} <= paths
    assert pp.require_platform_admin_request in [d.dependency for d in pp.router.dependencies]
    with pytest.raises(Exception):
        pp.PoolPriceApply(confirm="yes", listing_keys=[KEY_A])
    with pytest.raises(Exception):
        pp.PoolPriceApply(confirm=pp.CONFIRMATION, listing_keys=[])


def test_the_module_never_prices_from_market_data():
    source = open(pp.__file__, encoding="utf-8").read()
    for word in ("market_value", "reference_market", "cardmarket", "asking"):
        assert word not in source.lower().split('"""', 2)[2], word
