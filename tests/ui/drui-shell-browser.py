"""The light app shell (UI-3) in a real browser: pictures and layout checks, shell off and on.

Not a CI job: it needs Playwright's Chromium. Run it before a change to drui-shell.* or the bar in
dr-ui.css is merged, and attach the pictures to the pull request:

    DRUI_SHELL_OUT=/tmp/drui-shell CHROMIUM_EXECUTABLE=/path/to/chromium python tests/ui/drui-shell-browser.py

Part A is the seller page with synthetic data (the fixture in premium-hub-browser.py; no sign-in, no
network, writes refused), at 390 px and 1440 px, every view and four dialogs. With the shell on it fails on:
text below WCAG AA against the background behind it (each gradient stop counted), sideways scrolling,
the old navigation still showing, a bar that is not Collection / Search / Scan / Sell / Profile with one item
marked current, a bar item under 44 px or off the screen, or page content the bar would cover.
It also fails if a stamped page whose script has not run looks any different from the switch being off.

Part B is the real app run locally with a stubbed reader (scan_e2e_server.py): the scanner's camera
view and result sheet are photographed with the shell off and on and must match (at most 16 pixels,
each within 2 levels of 255), because the scanner is not part of UI-3. It also fails on anything the security policy blocked.

An emulated width is not a phone. The owner's own iPhone check is separate.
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
OUT = Path(os.environ.get("DRUI_SHELL_OUT", "/tmp/drui-shell"))
VIEWS = ("overview", "inventory", "search", "scan", "selling", "sales", "balance", "channels",
         "settlements", "more", "profile", "settings")
BAR = ["Collection", "Search", "Scan", "Sell", "Profile"]
CURRENT = {"overview": "Collection", "inventory": "Collection", "search": "Collection", "scan": "Scan",
           "selling": "Sell", "sales": "Sell", "balance": "Sell", "channels": "Sell", "settlements": "Sell",
           "more": "Profile", "profile": "Profile", "settings": "Profile"}


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sys.path.insert(0, str(REPO / "tests/ui"))
hub = load("premium_hub_browser", REPO / "tests/ui/premium-hub-browser.py")
ui_shell = load("ui_shell", REPO / "backend/app/ui_shell.py")

SWEEP = """() => {
  const nums=s=>(s.match(/rgba?\\([^)]+\\)/g)||[]).map(c=>{const v=c.match(/[\\d.]+/g).map(Number);return [v[0],v[1],v[2],v[3]??1]});
  const over=(a,b)=>[0,1,2].map(i=>a[i]*a[3]+b[i]*(1-a[3])).concat(1);
  const lum=c=>c.slice(0,3).map(v=>v/255).map(v=>v<=.04045?v/12.92:((v+.055)/1.055)**2.4).reduce((s,v,i)=>s+v*[.2126,.7152,.0722][i],0);
  const ratio=(a,b)=>{const l=[lum(a),lum(b)].sort((x,y)=>x-y);return (l[1]+.05)/(l[0]+.05)};
  // Every background a text could sit on: each gradient stop is tried as its own background.
  const backs=e=>{let set=[[244,247,251,1]];const chain=[];for(let n=e;n;n=n.parentElement)chain.unshift(n);
    for(const n of chain){const s=getComputedStyle(n);const c=nums(s.backgroundColor)[0]||[0,0,0,0];set=set.map(b=>over(c,b));
      const stops=nums(s.backgroundImage);if(stops.length){const next=[];for(const b of set)for(const st of stops)next.push(over(st,b));set=next.slice(0,64);}}
    return set};
  const root=document.querySelector('dialog[open]')||document.body,walker=document.createTreeWalker(root,NodeFilter.SHOW_TEXT),out=[],seen=new Set();
  for(let node=walker.nextNode();node;node=walker.nextNode()){
    const e=node.parentElement,text=node.textContent.trim();
    if(!e||!text||e.closest('script,style,option,[aria-hidden="true"],.sr-only'))continue;
    const s=getComputedStyle(e),r=e.getBoundingClientRect();
    if(!r.width||!r.height||s.visibility!=='visible')continue;
    let hidden=false;for(let p=e;p;p=p.parentElement){const ps=getComputedStyle(p);if(ps.display==='none'||ps.opacity==='0'||p.hidden)hidden=true}
    if(hidden||e.closest('button:disabled,input:disabled,select:disabled,textarea:disabled'))continue;
    const fg=nums(s.color)[0],worst=Math.min(...backs(e).map(b=>ratio(over(fg,b),b)));
    const large=parseFloat(s.fontSize)>=24||(parseFloat(s.fontSize)>=18.66&&parseFloat(s.fontWeight)>=700);
    if(worst>=(large?3:4.5))continue;
    const name=(typeof e.className==='string'&&e.className)||e.id||e.tagName,key=name+'|'+text;
    if(seen.has(key))continue;seen.add(key);
    out.push(`${name} "${text.slice(0,30)}" ${worst.toFixed(2)}:1`);
  }
  return out;
}"""

SHELL = """() => {
  const shown=e=>{if(!e)return false;const r=e.getBoundingClientRect();return r.width>0&&r.height>0&&getComputedStyle(e).visibility!=='hidden'};
  const bar=document.getElementById('drui-bar'),items=[...document.querySelectorAll('.drui-bar-item')];
  const content=document.querySelector('.owner-dashboard-content');
  return {bar:shown(bar),labels:items.map(i=>i.textContent.trim()),
    current:items.filter(i=>i.getAttribute('aria-current')==='page').map(i=>i.textContent.trim()),
    sizes:items.map(i=>{const r=i.getBoundingClientRect();return [Math.round(r.width),Math.round(r.height),r.left>=-1&&r.right<=innerWidth+1&&r.top>=-1&&r.bottom<=innerHeight+1]}),
    oldBar:shown(document.querySelector('.owner-topbar')),oldNav:shown(document.querySelector('.owner-sidebar')),
    barHeight:bar?Math.round(bar.getBoundingClientRect().height):0,
    padBottom:content?parseFloat(getComputedStyle(content).paddingBottom):0,
    padLeft:content?Math.round(content.getBoundingClientRect().left):0,
    barRight:bar?Math.round(bar.getBoundingClientRect().right):0,
    overflow:document.documentElement.scrollWidth>innerWidth+1};
}"""


def launch(playwright):
    options = {"headless": True}
    if os.getenv("CHROMIUM_EXECUTABLE"):
        options["executable_path"] = os.environ["CHROMIUM_EXECUTABLE"]
    return playwright.chromium.launch(**options)


def fixture_part(browser, failures: list[str]) -> None:
    for on in (False, True):
        mode = "on" if on else "off"
        # What /owner serves in this mode, minus its scripts (the fixture adds those itself).
        hub.source_html = lambda name, on=on: re.sub(
            r"<script\b[^>]*>.*?</script>", "",
            ui_shell.stamp_shell((hub.ROOT / name).read_text(encoding="utf-8"), enabled=on and name == "owner.html"),
            flags=re.S | re.I)
        for width in (390, 1440):
            page = browser.new_page(viewport={"width": width, "height": 844 if width <= 1000 else 900})
            page.set_default_timeout(10000)
            errors: list[str] = []
            page.on("pageerror", lambda error, errors=errors: errors.append(str(error)))
            hub.owner_fixture(page)
            if on:
                # Stamped, but the script has not run (a failed download): the page must look as it does with the
                # switch off, old navigation and all.
                hub.settle_images(page)
                page.screenshot(path=str(OUT / f"unready-{width}-overview.png"), animations="disabled")
                hub.script(page, "drui-shell.js")

            def check(surface: str, *, shell: bool = True) -> None:
                hub.settle_images(page)
                page.screenshot(path=str(OUT / f"{mode}-{width}-{surface}.png"))
                if not on:
                    return
                for finding in page.evaluate(SWEEP):
                    failures.append(f"{width}px {surface}: low contrast {finding}")
                if not shell:
                    return
                state = page.evaluate(SHELL)
                where = f"{width}px {surface}"
                if state["overflow"]:
                    failures.append(f"{where}: the page scrolls sideways")
                if not state["bar"] or state["oldBar"] or state["oldNav"]:
                    failures.append(f"{where}: bar shown={state['bar']}, old top bar={state['oldBar']}, old navigation={state['oldNav']}")
                if state["labels"] != BAR or state["current"] != [CURRENT[surface]]:
                    failures.append(f"{where}: bar {state['labels']} current {state['current']}")
                if any(w < 44 or h < 44 or not inside for w, h, inside in state["sizes"]):
                    failures.append(f"{where}: a bar item is under 44 px or off the screen {state['sizes']}")
                if width <= 1000 and state["padBottom"] < state["barHeight"]:
                    failures.append(f"{where}: the bar ({state['barHeight']} px) covers the end of the page ({state['padBottom']} px kept clear)")
                if width > 1000 and state["padLeft"] < state["barRight"]:
                    failures.append(f"{where}: the side bar covers the page")

            if not on:
                hub.settle_images(page)
                page.screenshot(path=str(OUT / f"ready-off-{width}-overview.png"), animations="disabled")
            for view in VIEWS:
                page.evaluate("view=>activateOwnerView(view,false)", view)
                if view == "search":
                    page.locator(".dr-browse-game").first.wait_for()
                check(view)
            page.evaluate("activateOwnerView('inventory',false)")
            page.locator(".owner-card-open-overlay").first.click()
            page.locator(".owner-item-dialog[open] .owner-item-values").wait_for()
            check("dialog-item", shell=False)
            page.get_by_role("button", name="Close item details", exact=True).click()
            page.locator("#owner-view-inventory [data-hub-add]").click()
            check("dialog-add", shell=False)
            page.locator("#hub-add-dialog").get_by_role("button", name="Import a collection").click()
            page.locator("#hub-add-dialog").get_by_role("button", name="Collectr", exact=False).click()
            page.locator("#owner-import-dialog[open]").wait_for()
            check("dialog-import", shell=False)
            page.locator("#owner-import-close").click()
            page.evaluate("activateOwnerView('sales',false)")
            page.locator(".owner-dispatch-fulfill").first.click()
            page.locator("#owner-fulfill-dialog[open]").wait_for()
            check("dialog-fulfil", shell=False)
            page.locator("#owner-fulfill-close").click()
            if page.evaluate("previewWrites.length"):
                failures.append(f"{width}px shell {mode}: the fixture attempted a write")
            failures.extend(f"{width}px shell {mode}: page error {error}" for error in errors)
            page.close()
            print(f"fixture: shell {mode}, {width}px", flush=True)


def unready_check(failures: list[str]) -> None:
    from PIL import Image, ImageChops

    for width in (390, 1440):
        off = Image.open(OUT / f"ready-off-{width}-overview.png").convert("RGB")
        stamped = Image.open(OUT / f"unready-{width}-overview.png").convert("RGB")
        changed = [] if off.size != stamped.size else [p for p in ImageChops.difference(off, stamped).getdata() if p != (0, 0, 0)]
        # Measured 23 Dec: 16 edge pixels of rounded boxes differ by 1 level in 255 between two renders.
        if off.size != stamped.size or len(changed) > 64 or any(max(p) > 2 for p in changed):
            failures.append(f"{width}px: a stamped page whose script has not run looks different from the switch being off "
                            f"({len(changed)} pixels)")
        print(f"script not run, {width}px: {len(changed)} of {off.size[0] * off.size[1]} pixels differ from switch off", flush=True)


def real_app_part(browser, failures: list[str]) -> None:
    from PIL import Image, ImageChops

    e2e = load("scan_early_e2e", REPO / "tests/ui/scan-early-e2e.py")
    from app.settings import get_settings

    for on in (False, True):
        mode = "on" if on else "off"
        os.environ["TCG_UI_SHELL_ENABLED"] = "true" if on else "false"
        get_settings.cache_clear()
        harness = e2e.Harness().start()
        try:
            for width in (390, 1280):
                run = e2e.Run(harness, browser, "chromium", width)
                page = run.owner_scanner(True)
                marked = page.evaluate("[document.body.dataset.druiShell||'', document.body.dataset.druiShellReady||'', !!document.getElementById('drui-bar')]")
                if marked != (["on", "on", True] if on else ["", "", False]):
                    failures.append(f"real app {width}px shell {mode}: page marked {marked}")
                page.wait_for_timeout(600)
                page.screenshot(path=str(OUT / f"scanner-{mode}-{width}-camera.png"), animations="disabled")
                harness.scenario = e2e.Scenario(e2e.KID_FREE, e2e.kid_result())
                run.scan(1)
                run.wait("the scan's answer", "() => window.dropRateScanner.items[0]?.status && window.dropRateScanner.items[0].status !== 'processing'")
                run.show_review()
                run.wait("the result sheet's pictures", "() => [...document.querySelectorAll('.dr-scan-review-list img')].every(i => i.complete)")
                page.wait_for_timeout(800)
                page.screenshot(path=str(OUT / f"scanner-{mode}-{width}-sheet.png"), animations="disabled")
                blocked = page.evaluate("window.__e2e ? __e2e.csp : []")
                if blocked:
                    failures.append(f"real app {width}px shell {mode}: the security policy blocked {blocked}")
                failures.extend(f"real app {width}px shell {mode}: page error {error[:200]}" for error in run.errors)
                run.page.close()
        finally:
            harness.stop()
        print(f"real app: shell {mode}", flush=True)
    for width in (390, 1280):
        for part in ("camera", "sheet"):
            off = Image.open(OUT / f"scanner-off-{width}-{part}.png").convert("RGB")
            lit = Image.open(OUT / f"scanner-on-{width}-{part}.png").convert("RGB")
            if off.size != lit.size:
                failures.append(f"scanner {part} at {width}px is a different size with the shell on")
                continue
            changed = [pixel for pixel in ImageChops.difference(off, lit).getdata() if pixel != (0, 0, 0)]
            # Measured 23 Dec: 4 corner pixels of one rounded box differ by 1 level in 255, where a
            # nearly opaque layer is blended over the page behind. Anything more than that fails.
            if len(changed) > 16 or any(max(pixel) > 2 for pixel in changed):
                failures.append(f"scanner {part} at {width}px looks different with the shell on: {len(changed)} pixels, "
                                f"largest step {max(max(pixel) for pixel in changed)} of 255")
            print(f"scanner {part} {width}px: {len(changed)} of {off.size[0] * off.size[1]} pixels differ", flush=True)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    failures: list[str] = []
    parts = os.getenv("DRUI_SHELL_PARTS", "fixture,real").split(",")
    with sync_playwright() as playwright:
        browser = launch(playwright)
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
