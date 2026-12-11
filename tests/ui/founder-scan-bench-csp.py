"""The scan bench labelling page at phone size, under the Content-Security-Policy production serves (9 Dec 2026).

On 9 Dec the page reached a founder's phone unstyled: its script injected a <style> element, which the
CSP (style-src 'self') blocks, so the overlay was never full screen. JSDOM tests cannot see that. This
test serves the founders' page with the exact policy main.py sets, runs the real script at 375x812 in
Chromium and WebKit, and FAILS on any CSP violation or console CSP message. It also checks the layout:
the overlay fills the screen, the photo fits the width, every choice is on screen without scrolling,
the stock pictures load through the bench's own image route, and the label review behaves the same.
Screenshots go to /tmp/drop-rate-business-layout/scan-bench. Local fixtures only, never production data.
"""
import json
import mimetypes
import re
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "backend/app/static"
OUT = Path("/tmp/drop-rate-business-layout/scan-bench")
WIDTH, HEIGHT = 375, 812
HOST = "scan-bench.test"


def production_csp() -> str:
    """The policy main.py sets on every answer, read from its source (r2 origin off, a test Supabase URL)."""
    main = (ROOT / "backend/app/main.py").read_text(encoding="utf-8")
    block = main[main.index('response.headers["Content-Security-Policy"] = ('):]
    block = block[:block.index("\n        )\n")]
    parts = re.findall(r'f?"((?:[^"\\]|\\.)*)"', block.split("=", 1)[1])
    policy = "".join(parts).replace("{r2_img_origin}", "").replace("{settings.supabase_url}", f"https://{HOST}")
    assert "style-src 'self'" in policy and "script-src 'self'" in policy and "{" not in policy, policy
    return policy


CARD_SVG = """<svg xmlns="http://www.w3.org/2000/svg" width="630" height="880" viewBox="0 0 630 880">
<rect width="630" height="880" rx="30" fill="#24406b"/><rect x="40" y="40" width="550" height="500" fill="#8fb3e8"/>
<text x="315" y="700" font-size="60" text-anchor="middle" fill="#fff">{label}</text></svg>"""
PHOTO_SVG = """<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="1600" viewBox="0 0 1200 1600">
<rect width="1200" height="1600" fill="#3b3b3b"/><rect x="250" y="200" width="700" height="1000" rx="40" fill="#24406b"/>
<text x="600" y="1400" font-size="70" text-anchor="middle" fill="#fff">scan photo</text></svg>"""

QUEUE = {
    "items": [{
        "run_id": "11111111-1111-4111-8111-111111111111", "queue_reason": "UNLABELLED",
        "photo_url": "/api/v1/founder/scan-bench/photo/11111111-1111-4111-8111-111111111111",
        "cards": [
            {"game": "One Piece", "card_number": "OP05-067", "name": "Usopp with a longer card name", "printings": [
                {"candidate_id": f"c{i}", "set_code": "OP05", "set_name": "Awakening of the New Era", "version": v,
                 "language": "English", "finish": None, "printing_label": lab, "label_class": "PICTURE",
                 "label_evidence": ["suffix"],
                 "image_url": f"/api/v1/founder/scan-bench/candidate-image/11111111-1111-4111-8111-111111111111/c{i}"}
                for i, (v, lab) in enumerate([(None, "Base"), ("Parallel", "Parallel (alt art)"),
                                              ("Promo", "Promo – Promotion card (stamp not known)")])]},
            {"game": "One Piece", "card_number": "OP05-068", "name": "Nami", "printings": [
                {"candidate_id": "n1", "set_code": "OP05", "set_name": "Awakening of the New Era", "version": None,
                 "language": "English", "finish": None, "image_url": None}]},
        ]}],
    "remaining": 230, "remaining_by_group": {"UNLABELLED": 218, "SELLER_RECHECK": 12},
    "done": 1, "labelled": {"PRINTING": 1}, "disputed": 0, "blind": True,
}
REVIEW = {"group": {"provider": "Punk Records", "system_code": "ONE_PIECE_CARD_GAME", "language": "English",
                    "number_key": "OP:5:67", "sample_class": "PICTURE", "printings": [
                        {"provider_id": "OP05-067", "set_name": "OP-05", "rarity": "R", "image_url": None,
                         "label": "Base", "class": "TEXT", "evidence": ["set: OP-05"]},
                        {"provider_id": "OP05-067_p1", "set_name": "OP-05", "rarity": "R", "image_url": None,
                         "label": "Parallel (alt art)", "class": "PICTURE", "evidence": ["picture differs"]}]},
          "done": 0, "left": 50, "sample_size": 50}

FIXTURE_JS = """
"use strict";
window.cspViolations = [];
document.addEventListener("securitypolicyviolation", e => cspViolations.push(e.violatedDirective + " " + (e.blockedURI || "")));
var state = {session: {access_token: "local-fixture"}};
var apiRequest = async (url) => {
  if (url.startsWith("/api/v1/founder/scan-bench/queue?")) return JSON.parse(%s);
  if (url === "/api/v1/founder/scan-bench/label-review") return JSON.parse(%s);
  if (url === "/api/v1/founder/scan-bench/label") return {label_id: "L1"};
  return {items: []};
};
""" % (json.dumps(json.dumps(QUEUE)), json.dumps(json.dumps(REVIEW)))

PAGE_SCRIPTS = ["__fixture__.js", "founder-scan-bench.js"]


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    policy = production_csp()
    source = (STATIC / "owner.html").read_text(encoding="utf-8")
    html = re.sub(r"<script\b[^>]*>.*?</script>", "", source, flags=re.S | re.I)
    html = html.replace("hub-restoring", "")   # the signed-in shell, as after the session check
    # The founders' panel area the script attaches to, then the two scripts, same-origin as in production.
    html = html.replace("</body>", '<div id="business-content"><section class="founder-control-groups"></section></div>'
                        + "".join(f'<script src="/assets/{name}"></script>' for name in PAGE_SCRIPTS) + "</body>")
    failures = []
    with sync_playwright() as p:
        for engine in ("chromium", "webkit"):
            browser = getattr(p, engine).launch()
            page = browser.new_page(viewport={"width": WIDTH, "height": HEIGHT})
            console = []
            requests = []
            page.on("console", lambda msg: console.append(msg.text))
            page.on("requestfailed", lambda req: requests.append(f"FAILED {req.url} {req.failure}"))

            def shot(target, name):
                """Screenshot without blaming the page: Playwright's WebKit screenshotter injects its own <style>
                (refused by the CSP); violations and console lines raised during the screenshot are dropped."""
                before_v = page.evaluate("() => cspViolations.length")
                before_c = len(console)
                target.screenshot(path=str(OUT / name), caret="initial")
                page.wait_for_timeout(300)   # the violation event and console line arrive a moment later
                page.evaluate("n => { cspViolations.length = n; }", before_v)
                del console[before_c:]
            page.on("pageerror", lambda error: console.append(f"pageerror: {error}"))

            def serve(route):
                url = urlsplit(route.request.url)
                if url.scheme in ("blob", "data"):
                    return route.continue_()   # the page's own in-memory pictures (WebKit routes them too)
                if url.hostname != HOST:
                    return route.abort()
                headers = {"Content-Security-Policy": policy}
                if url.path == "/owner":
                    return route.fulfill(status=200, headers=headers, content_type="text/html", body=html)
                if url.path == "/assets/__fixture__.js":
                    return route.fulfill(status=200, headers=headers, content_type="text/javascript", body=FIXTURE_JS)
                if url.path.startswith("/api/v1/"):
                    auth = route.request.all_headers().get("authorization")
                    requests.append(f"{route.request.method} {url.path} auth={'ok' if auth == 'Bearer local-fixture' else auth}")
                if url.path.startswith("/api/v1/founder/scan-bench/photo/"):
                    return route.fulfill(status=200, headers=headers, content_type="image/svg+xml", body=PHOTO_SVG)
                if url.path.startswith("/api/v1/founder/scan-bench/candidate-image/"):
                    label = url.path.rsplit("/", 1)[-1]
                    return route.fulfill(status=200, headers=headers, content_type="image/svg+xml",
                                         body=CARD_SVG.replace("{label}", label))
                file = (STATIC / url.path.removeprefix("/assets/")).resolve()
                if url.path.startswith("/assets/") and STATIC.resolve() in file.parents and file.is_file():
                    return route.fulfill(status=200, headers=headers,
                                         content_type=mimetypes.guess_type(file.name)[0] or "application/octet-stream",
                                         body=file.read_bytes())
                return route.fulfill(status=404, headers=headers, body="")

            # Screenshots use caret="initial": hiding the caret makes Playwright inject a <style>, which the CSP refuses.
            page.route("**/*", serve)
            page.goto(f"http://{HOST}/owner", wait_until="load")
            page.evaluate("""() => document.dispatchEvent(new CustomEvent("hub:founder-access", {detail: {allowed: true}}))""")
            panel = page.locator('[aria-label="Scan bench labelling"]')
            panel.wait_for(state="visible")
            assert "Help train the scanner: we show you a photo you scanned, you tap the card it really is." in panel.inner_text()
            assert not page.locator(".dr-bench-ids").is_visible(), "the scan id box sits behind Advanced"
            shot(panel, f"{engine}-panel.png")
            page.get_by_role("button", name="Open scan bench").click()
            page.locator(".dr-bench-card-row").first.wait_for(state="visible")
            try:
                page.wait_for_function("() => [...document.querySelectorAll('.dr-bench-card-row img')].every(i => i.complete && i.naturalWidth > 0)",
                                       timeout=15000)
                page.wait_for_function("() => { const i = document.querySelector('.dr-bench-photo'); return i && i.complete && i.naturalWidth > 0; }",
                                       timeout=15000)
            except Exception:
                state = page.evaluate("""() => ({
                  tiles: [...document.querySelectorAll('.dr-bench-card-row img')].map(i => [i.dataset.candidate, (i.getAttribute('src') || '').slice(0, 40), i.complete, i.naturalWidth]),
                  photo: (() => { const i = document.querySelector('.dr-bench-photo'); return i && [(i.getAttribute('src') || '').slice(0, 40), i.complete, i.naturalWidth]; })(),
                  violations: window.cspViolations })""")
                shot(page, f"{engine}-timeout.png")
                raise AssertionError(f"{engine}: pictures did not load: {state}; requests {requests}; console {console}")
            bad_auth = [r for r in requests if "auth=" in r and "auth=ok" not in r]
            if bad_auth:
                failures.append(f"{engine}: API calls without the founder's sign-in: {bad_auth}")
            layout = page.evaluate("""() => {
              const r = el => { const b = el.getBoundingClientRect(); return {x: b.x, y: b.y, w: b.width, h: b.height, bottom: b.bottom, right: b.right}; };
              const bench = document.querySelector('.dr-bench[aria-label="Scan bench"]');
              return {
                bench: r(bench), position: getComputedStyle(bench).position,
                photo: r(document.querySelector('.dr-bench-photo')),
                choices: [...bench.querySelectorAll(':scope > .dr-bench-bar .dr-bench-choice')].filter(b => !b.hidden).map(b => ({text: b.textContent, ...r(b)})),
                tiles: [...bench.querySelectorAll('.dr-bench-card-row')].map(r),
                styleNodes: document.querySelectorAll('style, [style]').length,
                bodyLocked: getComputedStyle(document.body).overflow,
                scrollWidth: document.querySelector('.dr-bench-body').scrollWidth,
              };
            }""")
            shot(page, f"{engine}-bench.png")
            problems = []
            b = layout["bench"]
            if layout["position"] != "fixed" or abs(b["x"]) > 1 or abs(b["y"]) > 1 or abs(b["w"] - WIDTH) > 1 or abs(b["h"] - HEIGHT) > 1:
                problems.append(f"overlay is not full screen: {layout['position']} {b}")
            if layout["photo"]["w"] > WIDTH + 1 or layout["photo"]["h"] > HEIGHT * 0.5:
                problems.append(f"photo does not fit: {layout['photo']}")
            if [c["text"] for c in layout["choices"]] != ["None of these", "Can't tell from this photo"]:   # step A: two cards
                problems.append(f"choices: {layout['choices']}")
            for c in layout["choices"]:
                if c["bottom"] > HEIGHT + 0.5 or c["y"] < 0 or c["h"] < 48 or c["right"] > WIDTH + 0.5:
                    problems.append(f"choice not fully on screen or too small: {c}")
            if any(t["w"] < WIDTH - 40 or t["h"] < 80 for t in layout["tiles"]):
                problems.append(f"card rows too small: {layout['tiles']}")
            if layout["scrollWidth"] > WIDTH + 1:
                problems.append(f"page scrolls sideways: {layout['scrollWidth']}")
            if layout["styleNodes"]:
                problems.append(f"{layout['styleNodes']} style element(s) or attribute(s) in the page")
            if layout["bodyLocked"] != "hidden":
                problems.append("the page behind the overlay still scrolls")
            # Tap the photo: full size, then back.
            page.locator(".dr-bench-photo").click()
            page.locator(".dr-bench-viewer").wait_for(state="visible")
            shot(page, f"{engine}-photo.png")
            page.locator(".dr-bench-viewer").click()
            page.locator(".dr-bench-viewer").wait_for(state="hidden")
            # Two cards: step A, then step B for the card with three versions.
            page.locator(".dr-bench-card-row .dr-bench-card-choose").first.click()
            page.locator(".dr-bench-version").nth(2).wait_for(state="visible")
            shot(page, f"{engine}-step-b.png")
            if page.locator(".dr-bench-version").count() != 3:
                problems.append("step B did not show the three versions")
            page.locator('.dr-bench-top [aria-label="Close"]').click()
            # The label review, from Advanced, under the same policy.
            page.locator(".dr-bench-advanced summary").click()
            page.get_by_role("button", name="Review printing labels").click()
            review = page.locator('[aria-label="Printing label review"]')
            review.locator(".dr-bench-tile").first.wait_for(state="visible")
            rv = page.evaluate("""() => {
              const el = document.querySelector('[aria-label="Printing label review"]').getBoundingClientRect();
              const buttons = [...document.querySelectorAll('[aria-label="Printing label review"] .dr-bench-choice')]
                .map(b => b.getBoundingClientRect()).map(b => ({bottom: b.bottom, h: b.height}));
              return {w: el.width, h: el.height, buttons};
            }""")
            shot(page, f"{engine}-review.png")
            if abs(rv["w"] - WIDTH) > 1 or abs(rv["h"] - HEIGHT) > 1:
                problems.append(f"review is not full screen: {rv}")
            if len(rv["buttons"]) != 3 or any(x["bottom"] > HEIGHT + 0.5 or x["h"] < 44 for x in rv["buttons"]):
                problems.append(f"review buttons not on screen: {rv['buttons']}")
            violations = page.evaluate("() => cspViolations")
            csp_console = [m for m in console if re.search(r"Content Security Policy|Content-Security-Policy|Refused to", m, re.I)]
            errors = [m for m in console if m.startswith("pageerror")]
            if violations or csp_console or errors:
                problems.append(f"CSP violations {violations}, console {csp_console}, errors {errors}")
            browser.close()
            failures += [f"{engine}: {p_}" for p_ in problems]
    assert not failures, "\n".join(failures)
    print(f"scan bench at {WIDTH}x{HEIGHT} under the production CSP: ok (screenshots in {OUT})")


if __name__ == "__main__":
    main()
