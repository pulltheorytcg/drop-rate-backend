"""UI-9: the in-app Shop reads the store's public list and hands over to Shopify's checkout."""
import asyncio

import httpx
import pytest
from fastapi import HTTPException

import app.ui_shop as shop
from app.ui_shell import stamp_shell


def product(variant=5, price="61.50", available=True, **changes):
    base = {"title": "Eevee 078/066 – Crimson Haze – Japanese – PSA 10", "handle": "eevee-078", "vendor": "Pokémon",
            "tags": ["Language:Japanese", "Condition:Near Mint"],
            "variants": [{"id": variant, "price": price, "available": available}],
            "images": [{"src": "https://cdn.shopify.com/s/files/a.webp?v=1"}]}
    base.update(changes)
    return base


def test_listing_trims_one_in_stock_product():
    assert shop.listing(product()) == {
        "variant_id": "5", "handle": "eevee-078", "name": "Eevee 078/066", "detail": "Crimson Haze",
        "game": "Pokémon", "language": "Japanese", "condition": None, "grade": "PSA 10", "price_minor": 6150,
        "image": "https://cdn.shopify.com/s/files/a.webp?v=1&width=360"}
    raw = shop.listing(product(title="Moltres 014/094 – Phantasmal Flames – English – Near Mint"))
    assert (raw["grade"], raw["condition"]) == (None, "Near Mint")


@pytest.mark.parametrize("bad", [
    None, "x", {}, product(available=False), product(available="true"), product(price="0.00"), product(price="abc"),
    product(price="-1"), product(variant="5"), product(variant=0), product(title=""), product(handle="../x"),
    product(variants=[]), product(variants=[{"id": 1, "price": "1.00", "available": True}] * 2),
])
def test_listing_refuses_anything_it_cannot_sell(bad):
    assert shop.listing(bad) is None


def test_listing_drops_an_image_from_elsewhere_but_keeps_the_item():
    for source in ("https://evil.example/a.png", "http://cdn.shopify.com/a.png", 'https://cdn.shopify.com/a".png', None):
        assert shop.listing(product(images=[{"src": source}]))["image"] is None
    assert shop.listing(product(images=[]))["image"] is None


def test_store_url_must_be_plain_https(monkeypatch):
    monkeypatch.delenv("TCG_UI_SHOP_STORE_URL", raising=False)
    assert shop.store_url() == "https://droprate.co.uk"
    for bad in ("http://droprate.co.uk", "https://droprate.co.uk/path", "https://a b", "javascript:alert(1)"):
        monkeypatch.setenv("TCG_UI_SHOP_STORE_URL", bad)
        assert shop.store_url() is None, bad
    monkeypatch.setenv("TCG_UI_SHOP_STORE_URL", "https://shop.example.com/")
    assert shop.store_url() == "https://shop.example.com"


@pytest.fixture
def store(monkeypatch):
    state = {"products": [product(5), product(6, "2.00", handle="b")], "calls": 0, "fail": None}

    async def fetch(url):
        state["calls"] += 1
        if state["fail"]:
            raise state["fail"]
        return [item for item in map(shop.listing, state["products"]) if item]

    monkeypatch.setattr(shop, "_fetch", fetch)
    monkeypatch.setattr(shop, "_cache", {"at": 0.0, "items": None})
    monkeypatch.setenv("TCG_UI_SHOP_ENABLED", "true")
    monkeypatch.delenv("TCG_UI_SHOP_STORE_URL", raising=False)
    return state


def run(coro):
    return asyncio.run(coro)


def test_listings_are_cached_for_browsing_but_reread_before_checkout(store):
    assert run(shop.shop_listings(user=None))["store"] == "https://droprate.co.uk"
    assert run(shop.shop_listings(user=None))["total"] == 2 and store["calls"] == 1
    shop._cache["at"] -= 31  # older than the checkout limit, younger than the browsing limit
    assert run(shop.shop_listings(user=None))["total"] == 2 and store["calls"] == 1
    result = run(shop.shop_checkout(shop.CheckoutRequest(variant_ids=["6", "5", "6"]), user=None))
    assert store["calls"] == 2
    assert result == {"checkout_url": "https://droprate.co.uk/cart/6:1,5:1", "item_count": 2, "total_minor": 6350}


def test_an_item_sold_while_in_the_basket_is_refused_by_name(store):
    run(shop.shop_listings(user=None))
    store["products"] = [product(5, available=False), product(6, "2.00", handle="b")]
    shop._cache["at"] -= 31
    with pytest.raises(HTTPException) as refused:
        run(shop.shop_checkout(shop.CheckoutRequest(variant_ids=["5", "6"]), user=None))
    assert refused.value.status_code == 409 and refused.value.detail["unavailable_variant_ids"] == ["5"]


def test_store_failure_gives_no_list_and_no_checkout_link(store):
    run(shop.shop_listings(user=None))
    store["fail"] = httpx.ConnectError("down")
    shop._cache["at"] -= 31
    with pytest.raises(HTTPException) as checkout:
        run(shop.shop_checkout(shop.CheckoutRequest(variant_ids=["5"]), user=None))
    assert checkout.value.status_code == 503
    shop._cache["at"] -= 600
    for failure in (httpx.ConnectError("down"), RuntimeError("store answered 429"), ValueError("not json")):
        store["fail"] = failure
        with pytest.raises(HTTPException) as listing:
            run(shop.shop_listings(user=None))
        assert listing.value.status_code == 503


@pytest.mark.parametrize("ids", [["abc"], ["5;rm"], ["0"], ["5:2"], [" 5"], ["5", "x"]])
def test_checkout_refuses_an_unreadable_basket(store, ids):
    with pytest.raises(HTTPException) as refused:
        run(shop.shop_checkout(shop.CheckoutRequest(variant_ids=ids), user=None))
    assert refused.value.status_code == 422 and store["calls"] == 0


def test_basket_size_is_bounded():
    for ids in ([], [str(n) for n in range(1, 22)]):
        with pytest.raises(ValueError):
            shop.CheckoutRequest(variant_ids=ids)


@pytest.mark.parametrize("value", [None, "false", "maybe"])
def test_switch_off_or_unreadable_is_not_found(store, monkeypatch, value):
    if value is None:
        monkeypatch.delenv("TCG_UI_SHOP_ENABLED")
    else:
        monkeypatch.setenv("TCG_UI_SHOP_ENABLED", value)
    for call in (shop.shop_listings(user=None), shop.shop_checkout(shop.CheckoutRequest(variant_ids=["5"]), user=None)):
        with pytest.raises(HTTPException) as hidden:
            run(call)
        assert hidden.value.status_code == 404
    assert store["calls"] == 0


def test_invalid_store_address_is_refused(store, monkeypatch):
    monkeypatch.setenv("TCG_UI_SHOP_STORE_URL", "http://insecure.example")
    with pytest.raises(HTTPException) as refused:
        run(shop.shop_listings(user=None))
    assert refused.value.status_code == 503 and store["calls"] == 0


def test_routes_need_a_signed_in_user():
    from fastapi.routing import APIRoute
    routes = [route for route in shop.router.routes if isinstance(route, APIRoute)]
    assert {route.path for route in routes} == {"/api/v1/shop/listings", "/api/v1/shop/checkout"}
    for route in routes:
        assert any(dep.call is shop.require_user for dep in route.dependant.dependencies), route.path


PAGE = '<html><head></head><body class="premium-hub"></body></html>'


def test_page_gets_the_shop_only_with_the_shell_and_its_own_switch():
    assert stamp_shell(PAGE, enabled=False, shop=True) == PAGE
    plain = stamp_shell(PAGE, enabled=True)
    assert "drui-shop" not in plain
    on = stamp_shell(PAGE, enabled=True, shop=True)
    assert 'data-drui-shop="on"' in on and on.count("/assets/drui-shop.css") == 1 and on.count("/assets/drui-shop.js") == 1


def test_script_and_stylesheet_fail_closed():
    from pathlib import Path
    static = Path("backend/app/static")
    script, css = (static / "drui-shop.js").read_text(), (static / "drui-shop.css").read_text()
    assert script.rstrip().endswith('body.dataset.druiShopReady = "on";\n})();')
    assert "innerHTML" not in script and "localStorage" not in script and "sessionStorage" not in script
    # Checkout opens in its own window; the app never leaves its own page, and the window starts blank.
    assert "location.assign" not in script and "location.href" not in script
    assert script.count("window.open(") == 1 and 'window.open("about:blank", "_blank")' in script
    rules = [line for line in css.splitlines() if "{" in line and not line.startswith(("/*", "@media", " ", "}"))]
    assert rules and all(line.startswith('body.premium-hub[data-drui-shop-ready="on"] #owner-view-shop') for line in rules)
    assert "!important" not in css
