#!/usr/bin/env python3
"""Look at the in-app Shop's checkout hand-over in a real browser, offline.

Not part of CI. Run it after a change to drui-shop.js or drui-shop.css:

    DRUI_SHOP_OUT=/tmp/drui-shop CHROMIUM_EXECUTABLE=/usr/bin/google-chrome python3 tests/ui/drui-shop-browser.py

It uses the offline fixture from premium-hub-browser.py with the shell and shop marks on, three synthetic
shop items, and a stand-in page for the store's cart address. It fails if: pressing Checkout moves the app
off its own page, the checkout window does not open on the store's cart address, the "Checkout is open"
panel is missing or scrolls sideways, a link that is not the store's cart opens anything, a blocked window
leaves no way to pay, or the page reports an error.

An emulated width is not a real phone, and a stand-in page is not Shopify: the owner's iPhone check and a
real purchase stay outstanding until he does them.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
from pathlib import Path

from playwright.sync_api import sync_playwright

REPO = Path(__file__).resolve().parents[2]
OUT = Path(os.environ.get("DRUI_SHOP_OUT", "/tmp/drui-shop"))
_spec = importlib.util.spec_from_file_location("drui_shell_browser", REPO / "tests/ui/drui-shell-browser.py")
shell = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(shell)
hub, ui_shell = shell.hub, shell.ui_shell

ITEMS = [
    {"variant_id": "5", "handle": "a", "name": "Synthetic card A 001/100", "detail": "Synthetic set", "game": "Pokémon",
     "language": "Japanese", "condition": None, "grade": "PSA 10", "price_minor": 6150, "image": None},
    {"variant_id": "6", "handle": "b", "name": "Synthetic card B 002/100", "detail": "Synthetic set", "game": "One Piece",
     "language": "English", "condition": "Near Mint", "grade": None, "price_minor": 2000, "image": None},
    {"variant_id": "7", "handle": "c", "name": "Synthetic card C 003/100", "detail": "Synthetic set", "game": "Pokémon",
     "language": "English", "condition": "Near Mint", "grade": None, "price_minor": 100, "image": None},
]
API = """([items, link]) => {
  const old = apiRequest; window.shopPosts = 0; window.shopSold = false;
  apiRequest = async (url, options = {}) => {
    if (url === '/api/v1/shop/listings') return {items: window.shopSold ? items.slice(1) : items, store: 'https://droprate.co.uk'};
    if (url === '/api/v1/shop/checkout') {
      window.shopPosts += 1;
      if (window.shopSold) throw new Error('Some items in your basket have just sold. They have been removed.');
      return {checkout_url: link, item_count: 2, total_minor: 8150};
    }
    return old(url, options);
  };
}"""


def open_shop(context, link: str, width: int, errors: list[str]):
    page = context.new_page()
    page.set_viewport_size({"width": width, "height": 844 if width <= 1000 else 900})
    page.set_default_timeout(10000)
    page.on("pageerror", lambda error: errors.append(str(error)))
    hub.owner_fixture(page)
    hub.script(page, "drui-shell.js")
    page.evaluate(API, [ITEMS, link])
    hub.script(page, "drui-shop.js")
    page.locator('[data-drui-bar="shop"]').click()
    page.locator(".drui-shop-item").first.wait_for()
    adds = page.locator(".drui-shop-add")
    adds.nth(0).click()
    adds.nth(1).click()
    return page


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    failures: list[str] = []
    hub.source_html = lambda name: re.sub(
        r"<script\b[^>]*>.*?</script>", "",
        ui_shell.stamp_shell((hub.ROOT / name).read_text(encoding="utf-8"), enabled=name == "owner.html", shop=True),
        flags=re.S | re.I)
    with sync_playwright() as playwright:
        browser = shell.launch(playwright)
        for width in (390, 1440):
            context = browser.new_context()
            context.route(re.compile(r"^https://droprate\.co\.uk/cart/"), lambda route: route.fulfill(
                content_type="text/html", body="<title>Stand-in checkout</title><h1>Stand-in for Shopify checkout</h1>"))
            errors: list[str] = []
            where = f"{width}px"

            # 1. Checkout opens the store's cart address in its own window; the app stays where it is.
            page = open_shop(context, "https://droprate.co.uk/cart/5:1,6:1", width, errors)
            before = page.url
            page.screenshot(path=str(OUT / f"{width}-1-basket.png"))
            with context.expect_page() as opened:
                page.locator(".drui-shop-checkout > .drui-button--main").click()
            tab = opened.value
            tab.wait_for_url("https://droprate.co.uk/cart/5:1,6:1")
            page.locator(".drui-shop-waiting").wait_for()
            if page.url != before:
                failures.append(f"{where}: the app left its own page ({page.url})")
            if tab.evaluate("window.opener") is not None:
                failures.append(f"{where}: the checkout window can reach back into the app")
            state = page.evaluate("""() => { const w=document.querySelector('.drui-shop-waiting'), r=w.getBoundingClientRect();
              return {inside: r.left>=0 && r.right<=innerWidth+1, sideways: document.documentElement.scrollWidth>innerWidth+1,
                pay: getComputedStyle(document.querySelector('.drui-shop-checkout > .drui-button--main')).display,
                again: w.querySelector('a').href, small: [...w.querySelectorAll('button,a')].filter(e=>e.getBoundingClientRect().height<32).length}; }""")
            if not state["inside"] or state["sideways"] or state["pay"] != "none" or state["small"]:
                failures.append(f"{where}: checkout-open panel is wrong {json.dumps(state)}")
            if state["again"] != "https://droprate.co.uk/cart/5:1,6:1":
                failures.append(f"{where}: 'Open checkout again' points at {state['again']}")
            page.screenshot(path=str(OUT / f"{width}-2-checkout-open.png"))

            # 2. "I've finished" after the cards sold: they leave the basket and the buyer is told.
            tab.close()
            page.evaluate("window.shopSold = true")
            page.get_by_role("button", name="I've finished").click()
            page.wait_for_function("document.querySelector('.drui-shop-status').textContent.includes('have sold were taken out')")
            page.screenshot(path=str(OUT / f"{width}-3-finished.png"))
            if page.locator(".drui-shop-waiting").is_visible():
                failures.append(f"{where}: the checkout-open panel stayed after finishing")
            if page.locator(".drui-shop-more").is_visible():
                failures.append(f"{where}: 'Show more' shows with nothing more to show")
            page.close()

            # 3. A link that is not the store's cart: the blank window is closed and nothing is opened.
            page = open_shop(context, "https://evil.example/cart/5:1", width, errors)
            pages_before = len(context.pages)
            page.locator(".drui-shop-checkout > .drui-button--main").click()
            page.wait_for_function("document.querySelector('.drui-shop-status').textContent.includes('could not be opened')")
            page.wait_for_timeout(300)
            if len(context.pages) != pages_before or page.locator(".drui-shop-waiting").is_visible():
                failures.append(f"{where}: a link outside the store opened something")
            page.close()

            # 4. The browser gives no window: the app says so and offers a plain link to the same checkout.
            page = open_shop(context, "https://droprate.co.uk/cart/5:1,6:1", width, errors)
            page.evaluate("window.open = () => null")
            page.locator(".drui-shop-checkout > .drui-button--main").click()
            page.locator(".drui-shop-waiting").wait_for()
            blocked = page.evaluate("[document.querySelector('.drui-shop-status').textContent, document.querySelector('.drui-shop-waiting a').href]")
            if "Open checkout again" not in blocked[0] or blocked[1] != "https://droprate.co.uk/cart/5:1,6:1":
                failures.append(f"{where}: a blocked window leaves no way to pay {blocked}")
            page.screenshot(path=str(OUT / f"{width}-4-blocked.png"))
            page.close()

            failures.extend(f"{where}: page error {error}" for error in errors)
            context.close()
        browser.close()
    print(json.dumps({"out": str(OUT), "failures": failures}, indent=2))
    raise SystemExit(1 if failures else 0)


if __name__ == "__main__":
    main()
