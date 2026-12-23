#!/usr/bin/env python3
"""Look at the collect screens (UI-4) with TCG_UI_COLLECT_ENABLED off and on, both over the light shell.

Not part of CI. Run it after a change to drui-collect.css, drui-collect.js or the screens they sit over,
and attach the pictures to the pull request:

    DRUI_COLLECT_OUT=/tmp/drui-collect python3 tests/ui/drui-collect-browser.py

Part A uses the offline fixture from premium-hub-browser.py (synthetic data, no network, writes blocked)
at 390 px and 1,440 px. "shell" pictures are the screens before this task (shell on, collect off);
"collect" pictures are after. With collect on it fails on: text under 4.5:1 (3:1 for large text), a page
that scrolls sideways, the bar missing, more than one main button on a screen, a quick filter or main
button under 44 px, any page error, any attempted write. It also fails if a page stamped for collect whose
script has not run looks different from the shell alone.

Part B starts the real application locally with both switches on and fails if the page's security policy
blocks anything or the page reports an error on the summary, the collection or an item.

An emulated width is not a real phone: the owner's iPhone check stays outstanding until he does it.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

REPO = Path(__file__).resolve().parents[2]
OUT = Path(os.environ.get("DRUI_COLLECT_OUT", "/tmp/drui-collect"))


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sys.path.insert(0, str(REPO / "tests/ui"))
sys.path.insert(0, str(REPO / "backend"))
shell = load("drui_shell_browser", REPO / "tests/ui/drui-shell-browser.py")
hub, ui_shell = shell.hub, shell.ui_shell

SCREEN = """() => {
  const shown=e=>{if(!e)return false;const r=e.getBoundingClientRect();return r.width>0&&r.height>0&&getComputedStyle(e).visibility!=='hidden'};
  const root=document.querySelector('dialog[open]')||document.querySelector('[data-owner-view-panel]:not(.hidden)');
  const size=e=>{const r=e.getBoundingClientRect();return [Math.round(r.width),Math.round(r.height)]};
  return {bar:shown(document.getElementById('drui-bar')),
    main:[...root.querySelectorAll('.drui-button--main')].filter(shown).map(e=>e.textContent.trim()),
    small:[...root.querySelectorAll('.drui-button--main,.drui-button--second,.drui-filter')].filter(shown).filter(e=>size(e)[1]<44).map(e=>e.textContent.trim()+' '+size(e)),
    overflow:document.documentElement.scrollWidth>innerWidth+1};
}"""


def fixture_part(browser, failures: list[str]) -> None:
    for collect in (False, True):
        mode = "collect" if collect else "shell"
        hub.source_html = lambda name, collect=collect: re.sub(
            r"<script\b[^>]*>.*?</script>", "",
            ui_shell.stamp_shell((hub.ROOT / name).read_text(encoding="utf-8"), enabled=name == "owner.html", collect=collect),
            flags=re.S | re.I)
        for width in (390, 1440):
            page = browser.new_page(viewport={"width": width, "height": 844 if width <= 1000 else 900})
            page.set_default_timeout(10000)
            errors: list[str] = []
            page.on("pageerror", lambda error, errors=errors: errors.append(str(error)))
            hub.owner_fixture(page)
            hub.script(page, "drui-shell.js")

            def picture(name: str) -> None:
                hub.settle_images(page)
                page.screenshot(path=str(OUT / f"{name}.png"), animations="disabled")

            def check(surface: str, *, bar: bool = True) -> None:
                picture(f"{mode}-{width}-{surface}")
                if not collect:
                    return
                where = f"{width}px {surface}"
                for finding in page.evaluate(shell.SWEEP):
                    failures.append(f"{where}: low contrast {finding}")
                state = page.evaluate(SCREEN)
                if state["overflow"]:
                    failures.append(f"{where}: the page scrolls sideways")
                if bar and not state["bar"]:
                    failures.append(f"{where}: the bar is missing")
                if len(state["main"]) > 1:
                    failures.append(f"{where}: more than one main button {state['main']}")
                if state["small"]:
                    failures.append(f"{where}: under 44 px tall {state['small']}")

            def views(prefix: str | None = None) -> None:
                for view in ("overview", "inventory"):
                    page.evaluate("view=>activateOwnerView(view,false)", view)
                    page.wait_for_timeout(500)
                    if prefix:
                        picture(f"{prefix}-{width}-{view}")
                    else:
                        check(view)

            if collect:
                # Stamped for collect, but its script has not run: the screens must be the shell's.
                views("unready")
                hub.script(page, "drui-collect.js")
                if page.evaluate("document.body.dataset.druiCollectReady") != "on":
                    failures.append(f"{width}px: the collect script did not mark the page ready")
            views()
            page.evaluate("activateOwnerView('search',false)")
            page.locator(".dr-browse-game").first.wait_for()
            check("search")
            page.evaluate("scrollTo(0, document.documentElement.scrollHeight)")
            check("search-end")
            if collect:
                page.locator(".drui-collect-other button").click()
                page.locator("#hub-add-dialog[open]").wait_for()
                check("other-ways", bar=False)
                shown = page.evaluate("[...document.querySelectorAll('#hub-add-dialog .hub-add-choice')].filter(n=>n.getBoundingClientRect().height>0).map(n=>n.querySelector('strong').textContent)")
                if "Scan an item" in shown or "Search the catalogue" in shown or len(shown) < 3:
                    failures.append(f"{width}px other ways to add shows {shown}")
                page.locator("#hub-add-dialog").get_by_role("button", name="Close add item").click()
            page.evaluate("activateOwnerView('inventory',false)")
            page.locator("#owner-collection-filter-trigger").click()
            page.locator("#owner-collection-filter-dialog[open]").wait_for()
            page.evaluate("document.querySelector('#owner-collection-filter-dialog .owner-collection-filter-body').scrollTo(0,99999)")
            check("filter", bar=False)
            if collect:
                # The moved grid/list switch still changes the layout the page keeps.
                page.locator("#owner-collection-filter-dialog #owner-inventory-list-toggle").click()
                if page.evaluate("state.inventory.layout") != "list":
                    failures.append(f"{width}px: the list switch inside Filter did not change the layout")
                page.locator("#owner-collection-filter-dialog #owner-inventory-grid-toggle").click()
            page.keyboard.press("Escape")
            page.locator(".owner-card-open-overlay").first.click()
            page.locator(".owner-item-dialog[open] .owner-item-values").wait_for()
            check("item", bar=False)
            page.locator(".owner-item-sell-open").click()
            page.wait_for_timeout(700)
            check("item-sell", bar=False)
            if page.evaluate("previewWrites.length"):
                failures.append(f"{width}px {mode}: the fixture attempted a write")
            failures.extend(f"{width}px {mode}: page error {error}" for error in errors)
            page.close()
            print(f"fixture: {mode}, {width}px", flush=True)


def unready_check(failures: list[str]) -> None:
    from PIL import Image, ImageChops

    for width in (390, 1440):
        for view in ("overview", "inventory"):
            before = Image.open(OUT / f"shell-{width}-{view}.png").convert("RGB")
            stamped = Image.open(OUT / f"unready-{width}-{view}.png").convert("RGB")
            changed = [] if before.size != stamped.size else [p for p in ImageChops.difference(before, stamped).getdata() if p != (0, 0, 0)]
            # Two renders of the same page can differ by a few edge pixels, one level in 255 (measured in UI-3).
            if before.size != stamped.size or len(changed) > 64 or any(max(p) > 2 for p in changed):
                failures.append(f"{width}px {view}: stamped for collect but script not run looks different from the shell alone ({len(changed)} pixels)")
            print(f"collect script not run, {width}px {view}: {len(changed)} pixels differ from the shell alone", flush=True)


def real_app_part(browser, failures: list[str]) -> None:
    e2e = load("scan_early_e2e", REPO / "tests/ui/scan-early-e2e.py")
    from app.settings import get_settings

    os.environ["TCG_UI_SHELL_ENABLED"] = "true"
    os.environ["TCG_UI_COLLECT_ENABLED"] = "true"
    get_settings.cache_clear()
    harness = e2e.Harness().start()
    try:
        for width in (390, 1280):
            run = e2e.Run(harness, browser, "chromium", width)
            page = run.owner_scanner(True)
            marked = page.evaluate("[document.body.dataset.druiShellReady||'', document.body.dataset.druiCollect||'', document.body.dataset.druiCollectReady||'']")
            if marked != ["on", "on", "on"]:
                failures.append(f"real app {width}px: page marked {marked}")
            page.evaluate("document.querySelector('dialog.dr-scanner[open]')?.close()")
            for view in ("overview", "inventory", "search"):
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
        os.environ.pop("TCG_UI_COLLECT_ENABLED", None)
        os.environ.pop("TCG_UI_SHELL_ENABLED", None)
        get_settings.cache_clear()
    print("real app: shell and collect on", flush=True)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    failures: list[str] = []
    parts = os.getenv("DRUI_COLLECT_PARTS", "fixture,real").split(",")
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
