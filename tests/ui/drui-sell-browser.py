#!/usr/bin/env python3
"""Look at the selling screens (UI-6) with TCG_UI_SELL_ENABLED off and on, both over the light shell.

Not part of CI. Run it after a change to drui-sell.css, drui-sell.js or the screens they sit over, and
attach the pictures to the pull request:

    DRUI_SELL_OUT=/tmp/drui-sell python3 tests/ui/drui-sell-browser.py

Part A uses the offline fixture from premium-hub-browser.py (synthetic data, no network, writes blocked)
at 390 px and 1,440 px. "shell" pictures are the screens before this task (shell on, sell off); "sell"
pictures are after. Two synthetic sold cards are drawn through the page's own renderSales, one with fees
recorded and one without. With sell on it fails on: text under 4.5:1 (3:1 for large text), a page that
scrolls sideways, the bar or the tabs missing, a tab under 44 px, the wrong tab marked, a sold card whose
fees are not recorded showing an amount as what you receive (table or phone card), any page error, any attempted write. It also
fails if a page stamped for sell whose script has not run looks different from the shell alone.

Part B starts the real application locally with the shell and sell switches on and fails if the page's
security policy blocks anything or the page reports an error on any of the three tabs.

An emulated width is not a real phone: the owner's iPhone check stays outstanding until he does it.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

REPO = Path(__file__).resolve().parents[2]
OUT = Path(os.environ.get("DRUI_SELL_OUT", "/tmp/drui-sell"))
sys.path.insert(0, str(REPO / "tests/ui"))
sys.path.insert(0, str(REPO / "backend"))
import importlib.util

_spec = importlib.util.spec_from_file_location("drui_shell_browser", REPO / "tests/ui/drui-shell-browser.py")
shell = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(shell)
hub, ui_shell = shell.hub, shell.ui_shell

VIEWS = (("sales", "Orders"), ("selling", "For sale"), ("balance", "Payouts"), ("settlements", "Payouts"))
SALES = [
    {"name": "Swinub", "card_number": "106/100", "order_number": "1005", "source": "EBAY", "sold_at": "2026-12-08T10:00:00Z",
     "net_sale_minor": 1654, "commission_minor": 165, "platform_fee_minor": 97, "owner_proceeds_minor": 1392,
     "fees_reconciled": True, "financials_complete": True},
    {"name": "Mega Charizard X ex", "card_number": "223/193", "order_number": "1006", "source": "SHOPIFY",
     "sold_at": "2026-12-22T10:00:00Z", "net_sale_minor": 4767, "commission_minor": 477, "owner_proceeds_minor": 4290,
     "fees_reconciled": False, "financials_complete": False},
]
SCREEN = """() => {
  const shown=e=>{if(!e)return false;const r=e.getBoundingClientRect();return r.width>0&&r.height>0&&getComputedStyle(e).visibility!=='hidden'};
  const tabs=[...document.querySelectorAll('.drui-sell-tabs .drui-tab')];
  return {bar:shown(document.getElementById('drui-bar')), tabs:tabs.filter(shown).length,
    small:tabs.filter(shown).filter(e=>e.getBoundingClientRect().height<44).map(e=>e.textContent),
    chosen:tabs.filter(e=>e.getAttribute('aria-selected')==='true').map(e=>e.textContent),
    title:shown(document.getElementById('owner-page-title'))?document.getElementById('owner-page-title').textContent:'',
    back:[...document.querySelectorAll('[data-owner-view-panel]:not(.hidden) .workspace-back')].filter(shown).length,
    receive:[[...document.querySelectorAll('#owner-sales-body tr')].map(r=>r.cells[6]?.textContent),
             [...document.querySelectorAll('#owner-view-sales .hub-transaction-amount')].filter(shown).map(e=>e.textContent)],
    overflow:document.documentElement.scrollWidth>innerWidth+1};
}"""


def fixture_part(browser, failures: list[str]) -> None:
    for sell in (False, True):
        mode = "sell" if sell else "shell"
        hub.source_html = lambda name, sell=sell: re.sub(
            r"<script\b[^>]*>.*?</script>", "",
            ui_shell.stamp_shell((hub.ROOT / name).read_text(encoding="utf-8"), enabled=name == "owner.html", sell=sell),
            flags=re.S | re.I)
        for width in (390, 1440):
            page = browser.new_page(viewport={"width": width, "height": 844 if width <= 1000 else 900})
            page.set_default_timeout(10000)
            errors: list[str] = []
            page.on("pageerror", lambda error, errors=errors: errors.append(str(error)))
            hub.owner_fixture(page)
            hub.script(page, "drui-shell.js")

            def show(view: str, name: str, *, full: bool = False) -> None:
                page.evaluate("view=>activateOwnerView(view,false)", view)
                page.wait_for_timeout(600)
                if view == "sales":
                    page.evaluate("rows=>renderSales(rows)", SALES)
                hub.settle_images(page)
                page.screenshot(path=str(OUT / f"{name}.png"), animations="disabled", full_page=full)

            if sell:
                # Stamped for sell, but its script has not run: the screens must be the shell's.
                for view, _ in VIEWS[:3]:
                    show(view, f"unready-{width}-{view}")
                hub.script(page, "drui-sell.js")
                if page.evaluate("document.body.dataset.druiSellReady") != "on":
                    failures.append(f"{width}px: the sell script did not mark the page ready")
            for view, tab in VIEWS:
                show(view, f"{mode}-{width}-{view}")
                show(view, f"{mode}-{width}-{view}-full", full=True)
                if not sell:
                    continue
                where = f"{width}px {view}"
                for finding in page.evaluate(shell.SWEEP):
                    failures.append(f"{where}: low contrast {finding}")
                state = page.evaluate(SCREEN)
                if state["overflow"]:
                    failures.append(f"{where}: the page scrolls sideways")
                if not state["bar"]:
                    failures.append(f"{where}: the bar is missing")
                if state["tabs"] != 3 or state["small"]:
                    failures.append(f"{where}: tabs shown {state['tabs']}, under 44 px {state['small']}")
                if state["chosen"] != [tab]:
                    failures.append(f"{where}: tab marked {state['chosen']}, expected {tab}")
                if state["back"]:
                    failures.append(f"{where}: an old back-to-Selling button is still shown")
                if view != "settlements" and state["title"] != "Selling":
                    failures.append(f"{where}: title reads {state['title']!r}")
                want = ["£13.92", "Fees not settled yet"]  # the two fixture sales: settled, and no fee recorded
                if view == "sales" and (state["receive"][0] != want or state["receive"][1] not in ([], want)):
                    failures.append(f"{where}: what-you-receive reads {state['receive']}")
            if sell:
                # The tabs and the bar are the way round the area.
                page.locator("#drui-bar .drui-bar-item", has_text="Sell").click()
                page.locator(".drui-sell-tabs .drui-tab", has_text="Payouts").click()
                if page.evaluate("document.querySelector('[data-owner-view-panel]:not(.hidden)').dataset.ownerViewPanel") != "balance":
                    failures.append(f"{width}px: the Payouts tab did not open Payouts")
                page.evaluate("activateOwnerView('more',false)")
                page.wait_for_timeout(400)
                hub.settle_images(page)
                page.screenshot(path=str(OUT / f"{mode}-{width}-profile.png"), animations="disabled")
                rows = page.evaluate("[...document.querySelectorAll('#owner-view-more .app-more-link')].filter(n=>n.getBoundingClientRect().height>0).map(n=>n.dataset.ownerJump)")
                if "sales" in rows or "settlements" in rows or rows.count("balance") != 1:
                    failures.append(f"{width}px Profile rows {rows}")
            if page.evaluate("previewWrites.length"):
                failures.append(f"{width}px {mode}: the fixture attempted a write")
            failures.extend(f"{width}px {mode}: page error {error}" for error in errors)
            page.close()
            print(f"fixture: {mode}, {width}px", flush=True)


def unready_check(failures: list[str]) -> None:
    from PIL import Image, ImageChops

    for width in (390, 1440):
        for view, _ in VIEWS[:3]:
            before = Image.open(OUT / f"shell-{width}-{view}.png").convert("RGB")
            stamped = Image.open(OUT / f"unready-{width}-{view}.png").convert("RGB")
            changed = [] if before.size != stamped.size else [p for p in ImageChops.difference(before, stamped).getdata() if p != (0, 0, 0)]
            # Two renders of the same page can differ by a few edge pixels, one level in 255 (measured in UI-3).
            if before.size != stamped.size or len(changed) > 64 or any(max(p) > 2 for p in changed):
                failures.append(f"{width}px {view}: stamped for sell but script not run looks different from the shell alone ({len(changed)} pixels)")
            print(f"sell script not run, {width}px {view}: {len(changed)} pixels differ from the shell alone", flush=True)


def real_app_part(browser, failures: list[str]) -> None:
    _e2e = importlib.util.spec_from_file_location("scan_early_e2e", REPO / "tests/ui/scan-early-e2e.py")
    e2e = importlib.util.module_from_spec(_e2e)
    _e2e.loader.exec_module(e2e)
    from app.settings import get_settings

    os.environ["TCG_UI_SHELL_ENABLED"] = "true"
    os.environ["TCG_UI_SELL_ENABLED"] = "true"
    get_settings.cache_clear()
    harness = e2e.Harness().start()
    try:
        for width in (390, 1280):
            run = e2e.Run(harness, browser, "chromium", width)
            page = run.owner_scanner(True)
            marked = page.evaluate("[document.body.dataset.druiShellReady||'', document.body.dataset.druiSell||'', document.body.dataset.druiSellReady||'']")
            if marked != ["on", "on", "on"]:
                failures.append(f"real app {width}px: page marked {marked}")
            page.evaluate("document.querySelector('dialog.dr-scanner[open]')?.close()")
            for view, _ in VIEWS:
                page.evaluate("view=>activateOwnerView(view,false)", view)
                page.wait_for_timeout(900)
                page.screenshot(path=str(OUT / f"real-{width}-{view}.png"), animations="disabled")
            blocked = page.evaluate("window.__e2e ? __e2e.csp : []")
            if blocked:
                failures.append(f"real app {width}px: the security policy blocked {blocked}")
            failures.extend(f"real app {width}px: page error {error[:200]}" for error in run.errors)
            run.page.close()
    finally:
        harness.stop()
        os.environ.pop("TCG_UI_SELL_ENABLED", None)
        os.environ.pop("TCG_UI_SHELL_ENABLED", None)
        get_settings.cache_clear()
    print("real app: shell and sell on", flush=True)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    failures: list[str] = []
    parts = os.getenv("DRUI_SELL_PARTS", "fixture,real").split(",")
    with sync_playwright() as playwright:
        browser = shell.launch(playwright)
        try:
            if "fixture" in parts:
                fixture_part(browser, failures)
                unready_check(failures)
            if "real" in parts:
                real_app_part(browser, failures)
        finally:
            browser.close()
    (OUT / "results.json").write_text(json.dumps({"synthetic_fixture": True, "production_calls": 0, "failures": failures}, indent=2))
    print(json.dumps({"output": str(OUT), "failures": failures}, indent=2))
    raise SystemExit(1 if failures else 0)


if __name__ == "__main__":
    main()
