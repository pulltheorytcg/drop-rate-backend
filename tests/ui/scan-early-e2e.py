"""Headless end-to-end test of the early sheet (Plan 25, 8 Dec 2026), on every scan entry page.

The real app runs locally (scan_e2e_server.py): the real /owner and /founders pages, their scripts, the real
/api/v1/recognition/status and /resolve routes (the event stream included) and the real security headers. Only the
reader behind /resolve, the founder/test-account check and the page's unrelated API answers are stubbed. The pages use
their own request functions: nothing in the browser is replaced.

Why: on 8 Dec the owner hub read the early sheet's stream as JSON and said "No match found" (flag turned off, #1525).
Every unit test was green because each faked the request function. This test is the gate for scanner changes.

Checked, with the flag off and on:
  /owner scanner: the free reader's card is drawn first (today's answer still pending), the early row (tiles with
    pictures through our proxy, labels that differ, "Mine isn't here"), a tap while pending says "Adding when
    checked…", a second scan while the first is pending, and the fall-back when streaming is unavailable (the server
    answers JSON; a proxy answers an unreadable stream).
  /owner single-photo upload and batch capture: today's answer, never a stream.
  /founders dashboard scanner: the early card first with the flag on, today's answer with it off.
"""
from __future__ import annotations

import base64
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from playwright.sync_api import sync_playwright  # noqa: E402
from scan_e2e_scenarios import KID_FREE, kid_result  # noqa: E402
from scan_e2e_server import USER_ID, Harness, Scenario, token  # noqa: E402

OUT = Path(os.getenv("SCAN_E2E_DIR", "/tmp/scan-early-e2e"))
# Scripts whose page errors fail this test (other panels see stubbed data and may complain; they are reported).
SCANNER_SCRIPTS = ("scanner-flow.js", "owner-recognition.js", "recognition-scanner.js", "hub-session.js", "scan-photos.js",
                   "owner-portal.js", "app.js")
TIMEOUT = 15000

SEED = """([key, value]) => { try { localStorage.setItem(key, value); } catch (_) {} }"""
WATCH = """() => {
  window.__e2e = {csp: [], errors: [], order: []};
  const note = what => { if (__e2e.order.length < 200) __e2e.order.push(what); };
  const play = HTMLMediaElement.prototype.play;
  HTMLMediaElement.prototype.play = function () { note('play:' + this.tagName.toLowerCase()); return play.apply(this, arguments); };
  new MutationObserver(list => { for (const m of list) for (const n of m.addedNodes) {
    if (n.nodeType !== 1) continue;
    for (const el of [n, ...n.querySelectorAll('video,audio,svg,img,style,link,iframe,canvas')]) {
      const t = el.tagName.toLowerCase();
      if (['video','audio','svg','style','link','iframe'].includes(t) || (t === 'img' && /svg/.test(el.getAttribute('src') || '')))
        note('add:' + t + (t === 'img' ? ':' + (el.getAttribute('src') || '').slice(0, 60) : ''));
    } } }).observe(document, {childList: true, subtree: true});
  const describe = n => !n ? '' : n.nodeType === 9 ? 'document' : (n.tagName || n.nodeName || '?').toLowerCase()
    + (n.id ? '#' + n.id : '') + (n.className && typeof n.className === 'string' ? '.' + n.className.trim().split(' ').join('.') : '');
  document.addEventListener('securitypolicyviolation', e => note('CSP:' + e.violatedDirective)) ;
  document.addEventListener('securitypolicyviolation', e => __e2e.csp.push({directive: e.violatedDirective,
    source: e.sourceFile || '', sample: e.sample || '', blocked: e.blockedURI || '', line: e.lineNumber || 0,
    target: describe(e.target), parent: describe(e.target && e.target.parentNode),
    styles: [...document.querySelectorAll('style')].map(n => describe(n.parentNode) + ':' + (n.textContent || '').slice(0, 60))}), true);
}"""
PHOTO = """seed => { const c = document.createElement('canvas'); c.width = 300; c.height = 420;
  const x = c.getContext('2d'); x.fillStyle = `hsl(${(seed * 47) % 360} 60% 45%)`; x.fillRect(0, 0, 300, 420);
  x.fillStyle = '#fff'; x.font = '28px sans-serif'; x.fillText('E2E ' + seed, 90, 210);
  return c.toDataURL('image/jpeg', 0.9); }"""


def session_seed() -> list[str]:
    session = {"access_token": token(int(time.time()) + 6 * 3600), "refresh_token": "e2e-refresh", "token_type": "bearer",
               "user": {"id": USER_ID, "email": "seller@example.test"}}
    return ["drop_rate_hub_session_device", json.dumps({"saved_at": int(time.time() * 1000), "session": session})]


class Run:
    def __init__(self, harness: Harness, browser, engine: str, width: int) -> None:
        self.harness, self.browser, self.engine, self.width = harness, browser, engine, width
        self.mobile = width < 900
        self.results: list[dict] = []
        self.page = None

    # ---- page helpers ------------------------------------------------------------------------------------------
    def open(self, path: str):
        if self.page:
            self.page.close()
        context = self.browser.new_context(viewport={"width": self.width, "height": 844 if self.mobile else 1000},
                                           has_touch=self.mobile)
        context.add_init_script(f"({SEED})({json.dumps(session_seed())})")
        context.add_init_script(f"({WATCH})()")
        page = context.new_page()
        page.set_default_timeout(TIMEOUT)
        self.errors: list[str] = []
        page.on("pageerror", lambda error: self.errors.append(error.message + " | " + (error.stack or "")))
        page.goto(self.harness.origin + path)
        self.page = page
        return page

    STATE = """() => { const s = window.dropRateScanner; return s ? {earlyOn: s.earlyOn, open: s.dialog?.open,
      settings: s.settingsStatus, items: s.items.map(i => ({status: i.status, error: i.error, early: i.early && {card: i.early.card,
      outcome: i.early.outcome, queued: !!i.early.queued, printings: (i.early.printings || []).length}}))} : 'no scanner'; }"""

    def wait(self, step: str, script: str) -> None:
        """page.wait_for_function, but a timeout names the step and shows the scanner's state."""
        try:
            self.page.wait_for_function(script)
        except Exception as error:
            try:
                state = self.page.evaluate(self.STATE)
            except Exception as inner:  # noqa: BLE001
                state = f"(state unreadable: {inner})"
            label = step or " ".join(script.split())[:120]
            raise AssertionError(f"waiting for {label}: {type(error).__name__}; scanner {state}") from None

    LOOK = """() => {
      const pick = ['.dr-scanner', '.dr-scan-camera, .dr-scan-video, video', '.dr-scan-review-list', '.dr-scan-review-list article',
        '[data-early-choice]', '[data-early-choice] img', '.dr-scan-version-label', '[data-early-not-here]', '.dr-scan-early-checking',
        '.dr-scan-review-footer', '[data-action="save"]'];
      const out = {};
      for (const sel of pick) {
        const n = document.querySelector(sel); if (!n) { out[sel] = null; continue; }
        const r = n.getBoundingClientRect(), c = getComputedStyle(n);
        out[sel] = {w: Math.round(r.width), h: Math.round(r.height), x: Math.round(r.left), y: Math.round(r.top),
          display: c.display, position: c.position, visibility: c.visibility, opacity: c.opacity, font: c.fontSize + ' ' + c.fontWeight,
          color: c.color, bg: c.backgroundColor, radius: c.borderRadius, shown: r.width > 0 && r.height > 0 && c.visibility !== 'hidden'};
      }
      return out; }"""

    def look(self, step: str) -> None:
        """What each part of the scanner looks like at this step, logged per engine so Safari and Chrome compare line by line."""
        print("LOOK " + json.dumps({"engine": self.engine, "width": self.width, "step": step, "parts": self.page.evaluate(self.LOOK)}),
              flush=True)

    def shot(self, name: str) -> None:
        if not name.startswith("FAIL"):
            try:
                self.look(name)
            except Exception:  # noqa: BLE001 - a look is a report, never a failure
                pass
        OUT.mkdir(parents=True, exist_ok=True)
        self.page.screenshot(path=str(OUT / f"{self.engine}-{self.width}-{name}.png"))

    def photo(self, seed: int) -> str:
        return self.page.evaluate(PHOTO, seed)

    def check_page(self, name: str) -> None:
        ours = [e for e in self.errors if any(script in e for script in SCANNER_SCRIPTS)]
        assert not ours, f"{name}: a scanner script threw: {ours}"
        if self.errors:
            print(f"  note {name}: page errors outside the scanner (stubbed panels, not failing): {self.errors}", flush=True)
        csp = self.page.evaluate("window.__e2e ? __e2e.csp : []")
        # Since #1529 (8 Dec) the pages load with no CSP violation at all; any new one fails, whatever script caused it.
        if csp:
            order = self.page.evaluate("window.__e2e ? __e2e.order : []")
            print(f"  CSP-ORDER {self.engine} {self.width} {name}: {order}", flush=True)
        assert not csp, f"{name}: the security policy blocked something: {csp}"

    def pass_(self, name: str, **extra) -> None:
        self.check_page(name)
        self.results.append({"engine": self.engine, "width": self.width, "case": name, "passed": True, **extra})
        print(f"PASS {self.engine} {self.width} {name}", flush=True)

    # ---- the /owner scanner ------------------------------------------------------------------------------------
    def owner_scanner(self, flag: bool):
        self.harness.account = "owner"
        self.harness.flag(flag)
        page = self.open("/owner#scan")
        self.wait("", "() => !document.body.classList.contains('hub-restoring')")
        page.evaluate("""() => { const b = [...document.querySelectorAll('button')].find(b => b.offsetParent && /^(Open scanner|Scan)$/.test(b.innerText.trim()));
          if (b) b.click(); }""")
        self.wait("", "() => window.dropRateScanner && window.dropRateScanner.dialog.open")
        self.wait("", "() => window.dropRateScanner.settingsStatus !== 'loading'")
        return page

    def scan(self, seed: int) -> None:
        """A photo into the scanner the way a seller gives one: the file picker on a computer; on a phone (where
        the picker is not offered) the scanner's own capture entry."""
        if self.mobile:
            self.page.evaluate("d => { window.dropRateScanner.recognise(d); }", self.photo(seed))
        else:
            data = base64.b64decode(self.photo(seed).split(",", 1)[1])
            self.page.locator(".dr-scan-file").set_input_files({"name": f"card-{seed}.jpg", "mimeType": "image/jpeg", "buffer": data})

    def show_review(self) -> None:
        self.page.evaluate("() => window.dropRateScanner.showReview()")

    def case_flag_off(self) -> None:
        page = self.owner_scanner(False)
        assert page.evaluate("() => window.dropRateScanner.earlyOn") is False
        self.harness.scenario = Scenario(KID_FREE, kid_result())
        before = len(self.harness.resolves)
        self.scan(1)
        self.wait("", "() => { const i = window.dropRateScanner.items[0]; return i && i.status !== 'processing'; }")
        call = self.harness.resolves[before]
        assert "text/event-stream" not in call["accept"] and not call["streamed"], call
        assert page.evaluate("() => !window.dropRateScanner.items[0].early"), "no early card with the flag off"
        self.show_review()
        self.wait("", "() => document.querySelector('.dr-scanner').textContent.includes('Kid & Killer')")
        assert page.locator("[data-early-choice]").count() == 0
        self.shot("owner-flag-off")
        self.pass_("owner-flag-off")

    def case_early(self) -> None:
        """Flag on: card first, the early row, a tap while pending, a second scan while pending."""
        page = self.owner_scanner(True)
        assert page.evaluate("() => window.dropRateScanner.earlyOn") is True, "the scanner asks for the stream"
        self.shot("owner-camera")
        first = Scenario(KID_FREE, kid_result(), gate=True)
        self.harness.scenario = first
        before = len(self.harness.resolves)
        self.scan(1)
        self.wait("", "() => window.dropRateScanner.items[0]?.early?.card?.number === 'EB01-003'")
        call = self.harness.resolves[before]
        assert "text/event-stream" in call["accept"] and call["streamed"], call
        assert not first.gate.is_set() and page.evaluate("() => window.dropRateScanner.items[0].status") == "processing", \
            "the free card is drawn while today's answer is still pending"
        self.show_review()
        self.wait("", "() => document.querySelectorAll('[data-early-choice]').length === 4")
        text = page.locator(".dr-scan-review-list").inner_text()
        assert "Kid & Killer" in text and "Checking" in text, text
        labels = page.locator("[data-early-choice] .dr-scan-version-label").all_inner_texts()
        assert len(set(labels)) == len(labels) == 4, labels
        assert not any(label.strip().isdigit() or "569901" in label for label in labels), labels
        self.wait("", """() => [...document.querySelectorAll('[data-early-choice] img')].every(i =>
          !i.hidden && i.complete && i.naturalWidth > 0)""")
        sources = page.eval_on_selector_all("[data-early-choice] img, .dr-scan-review-list img", "n => n.map(i => i.getAttribute('src') || '')")
        assert not [s for s in sources if s.startswith("http")], f"a picture straight from another site: {sources}"
        assert page.get_by_role("button", name="Mine isn't here").is_visible()
        self.shot("owner-early-row")
        # A tap while today's answer is pending (Fable, 8 Dec): queued, the camera is back at once for the next card,
        # and the scan strip says "Adding when checked…". Nothing is added yet.
        page.locator("[data-early-choice]").nth(0).click()
        self.wait("the camera back, with 'Adding when checked…' on the scan strip",
                  "() => window.dropRateScanner.view === 'camera' && !!window.dropRateScanner.items[0].early.queued"
                  " && document.querySelector('.dr-scanner').textContent.includes('Adding when checked')")
        assert first.gate.is_set() is False and self.harness.stubbed.count("POST /api/v1/recognition-intake") == 0
        self.shot("owner-adding-when-checked")
        # A second scan, from the camera, while the first is still pending.
        second = Scenario(KID_FREE, kid_result("20000000-0000-4000-8000-0000000e2e02"), gate=True)
        self.harness.scenario = second
        self.scan(2)
        self.wait("", "() => window.dropRateScanner.items.length === 2 && !!window.dropRateScanner.items[1].early")
        assert page.evaluate("() => window.dropRateScanner.items[0].status") == "processing"
        # "Mine isn't here" on the second scan while it is checking: nothing is queued, and every version of the number
        # opens once its answer is in.
        self.show_review()
        self.wait("the second scan's early row", "() => document.querySelectorAll('[data-early-not-here]').length >= 1")
        page.locator("[data-early-not-here]").last.click()
        self.wait("'Mine isn't here' taken", "() => window.dropRateScanner.items[1].early.notHere === true")
        self.shot("owner-mine-not-here")
        first.gate.set()
        second.gate.set()
        self.wait("", "() => window.dropRateScanner.items.every(i => i.status !== 'processing')")
        statuses = page.evaluate("() => window.dropRateScanner.items.map(i => [i.status, i.early && i.early.outcome])")
        assert statuses[0][1] == "agreed", statuses
        self.show_review()
        self.shot("owner-result-sheet")
        self.pass_("owner-early-sheet", statuses=statuses)

    def case_server_json(self) -> None:
        """Streaming unavailable on the server: the scanner asked for a stream and gets today's JSON answer."""
        page = self.owner_scanner(True)
        assert page.evaluate("() => window.dropRateScanner.earlyOn") is True
        self.harness.flag(False)   # the server stops streaming after the scanner was told it could ask
        self.harness.scenario = Scenario(KID_FREE, kid_result())
        before = len(self.harness.resolves)
        self.scan(3)
        self.wait("", "() => { const i = window.dropRateScanner.items[0]; return i && i.status !== 'processing'; }")
        call = self.harness.resolves[before]
        assert "text/event-stream" in call["accept"] and not call["streamed"], call
        item = page.evaluate("() => { const i = window.dropRateScanner.items[0]; return {status: i.status, error: i.error, early: !!i.early, top: i.candidates?.[0]?.candidate_snapshot?.name}; }")
        assert item["top"] == "Kid & Killer" and not item["early"] and not item["error"], item
        self.pass_("owner-fallback-json")

    def case_cut_stream(self) -> None:
        """A stream cut on the way (a proxy answers something that is not the event stream): the scanner sends the
        same photo once more (its stored run returns: nothing read or charged twice) and shows today's answer."""
        page = self.owner_scanner(True)
        seen = []

        first = [True]

        def proxy(route):   # only the first answer is cut
            accept = route.request.headers.get("accept", "")
            seen.append(accept)
            if first[0] and "text/event-stream" in accept:
                first[0] = False
                route.fulfill(status=200, headers={"Content-Type": "text/event-stream"}, body="<html>proxy page</html>")
            else:
                route.continue_()
        page.route("**/api/v1/recognition/resolve", proxy)
        self.harness.scenario = Scenario(KID_FREE, kid_result())
        self.scan(4)
        self.wait("", "() => { const i = window.dropRateScanner.items[0]; return i && i.status !== 'processing'; }")
        item = page.evaluate("() => { const i = window.dropRateScanner.items[0]; return {status: i.status, error: i.error, top: i.candidates?.[0]?.candidate_snapshot?.name, earlyOn: window.dropRateScanner.earlyOn}; }")
        assert len(seen) == 2 and all("text/event-stream" in accept for accept in seen), seen
        assert item["top"] == "Kid & Killer" and not item["error"], item
        self.pass_("owner-cut-stream-retried")

    # ---- the other doors ---------------------------------------------------------------------------------------
    PROBE = """async () => {
      const urls = {
        ebay: 'https://upload.wikimedia.org/wikipedia/commons/1/1b/EBay_logo.svg',
        whatnot: 'https://upload.wikimedia.org/wikipedia/commons/9/91/Whatnot_Logo_2025.svg',
        shopify: 'https://upload.wikimedia.org/wikipedia/commons/0/0e/Shopify_logo_2018.svg',
        naruto: '/assets/title-art/naruto.svg',
        dataWithStyle: 'data:image/svg+xml,' + encodeURIComponent('<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"><style>.a{fill:red}</style><rect class="a" width="10" height="10"/></svg>'),
        dataPlain: 'data:image/svg+xml,' + encodeURIComponent('<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"><rect fill="red" width="10" height="10"/></svg>')};
      const out = {};
      for (const [name, url] of Object.entries(urls)) {
        const before = __e2e.csp.length;
        const img = new Image(); img.src = url + (url.startsWith('data:') ? '' : (url.includes('?') ? '&' : '?') + 'probe=' + Date.now());
        document.body.append(img);
        await Promise.race([img.decode().catch(() => {}), new Promise(r => setTimeout(r, 3000))]);
        await new Promise(r => setTimeout(r, 400));
        out[name] = {refusals: __e2e.csp.length - before, loaded: img.naturalWidth > 0};
        img.remove();
      }
      // A bare <video>, one with playsinline/muted like the scanner's, and one playing a canvas stream.
      const videoCase = async (name, setup) => {
        const before = __e2e.csp.length;
        const v = document.createElement('video'); setup(v); document.body.append(v);
        await new Promise(r => setTimeout(r, 300));
        // play() can stay pending for ever on a <video> with nothing to play: never wait more than a second.
        await Promise.race([v.play().catch(() => {}), new Promise(r => setTimeout(r, 1000))]);
        await new Promise(r => setTimeout(r, 500));
        out[name] = {refusals: __e2e.csp.length - before, detail: __e2e.csp.slice(before)};
        v.remove();
      };
      await videoCase('videoBare', () => {});
      await videoCase('videoScannerLike', v => { v.muted = true; v.playsInline = true; v.autoplay = true; v.setAttribute('playsinline', ''); });
      await videoCase('videoCanvasStream', v => { const c = document.createElement('canvas'); c.width = 64; c.height = 64;
        c.getContext('2d').fillRect(0, 0, 64, 64); v.muted = true; v.playsInline = true; v.srcObject = c.captureStream(5); });
      __e2e.csp.length = 0;
      return out; }"""

    def case_svg_probe(self) -> None:
        """Diagnostic (8 Dec): which pictures does this engine refuse styles inside? Prints, never fails."""
        self.harness.account = "owner"
        self.harness.flag(False)
        page = self.open("/owner")
        self.wait("the hub", "() => !document.body.classList.contains('hub-restoring')")
        page.wait_for_timeout(1500)
        steps = {"home_load": page.evaluate("() => __e2e.csp.length")}
        page.evaluate("() => { __e2e.csp.length = 0; }")
        print(f"SVG-PROBE {self.engine} {self.width}: {json.dumps(page.evaluate(self.PROBE))}", flush=True)
        # Step by step (8 Dec): which action brings the refusal?
        page.evaluate("() => { __e2e.csp.length = 0; activateOwnerView('scan'); }")
        page.wait_for_timeout(2000)
        steps["enter_scan_view"] = page.evaluate("() => __e2e.csp.length")
        page.evaluate("() => { __e2e.csp.length = 0; document.querySelector('[data-owner-view=\"overview\"], button[aria-label=\"Overview\"]')?.click(); }")
        page.wait_for_timeout(1500)
        steps["leave_scan_view"] = page.evaluate("() => __e2e.csp.length")
        page.evaluate("() => { __e2e.csp.length = 0; activateOwnerView('scan'); }")
        page.wait_for_timeout(2000)
        steps["enter_scan_again"] = page.evaluate("() => __e2e.csp.length")
        page.evaluate("() => { __e2e.csp.length = 0; window.ownerRecognitionLaunchCamera?.(); }")
        page.wait_for_timeout(2000)
        steps["owner_camera"] = page.evaluate("() => __e2e.csp.length")
        page.evaluate("() => { __e2e.csp.length = 0; [...document.querySelectorAll('button')].find(b => b.offsetParent && /^(Open scanner|Scan)$/.test(b.innerText.trim()))?.click(); }")
        page.wait_for_timeout(2500)
        steps["open_scanner"] = page.evaluate("() => __e2e.csp.length")
        page.evaluate("() => { __e2e.csp.length = 0; }")
        print(f"CSP-STEPS {self.engine} {self.width}: {json.dumps(steps)}", flush=True)
        self.errors.clear()

    def case_owner_single_photo(self) -> None:
        self.harness.account = "owner"
        self.harness.flag(True)
        page = self.open("/owner#scan")
        # Opened straight on #scan, the page reads the scanner status by itself, with no tap from the seller (8 Dec:
        # it could enter Scan before owner-recognition.js had run, and "Recognise card" stayed disabled).
        self.wait("the scanner status read on a page opened on #scan", "() => state.ownerRecognition?.status?.configured === true")
        self.harness.scenario = Scenario(KID_FREE, kid_result())
        before = len(self.harness.resolves)
        data = base64.b64decode(self.photo(5).split(",", 1)[1])
        page.locator("#owner-scan-file").set_input_files({"name": "card.jpg", "mimeType": "image/jpeg", "buffer": data})
        self.wait("", "() => !document.getElementById('owner-scan-run').disabled")
        page.evaluate("() => document.getElementById('owner-scan-run').click()")
        self.wait("", "() => document.getElementById('owner-scan-result').textContent.includes('Kid & Killer')")
        call = self.harness.resolves[before]
        assert "text/event-stream" not in call["accept"], call
        self.shot("owner-single-photo")
        self.pass_("owner-single-photo")

    def case_owner_batch(self) -> None:
        self.harness.account = "owner"
        self.harness.flag(True)
        page = self.open("/owner#scan")
        self.wait("", "() => !document.body.classList.contains('hub-restoring')")
        self.harness.scenario = Scenario(KID_FREE, kid_result())
        before = len(self.harness.resolves)
        page.evaluate("d => ownerBatchRecognise(d)", self.photo(6))
        self.wait("", "() => !state.ownerRecognition.batch.processing")
        call = self.harness.resolves[before]
        assert "text/event-stream" not in call["accept"], call
        batch = page.evaluate("() => (state.ownerRecognition.batch.items || []).map(i => i.guess)")
        assert batch and "Kid & Killer" in json.dumps(batch), batch
        self.pass_("owner-batch")

    def case_founders_off(self) -> None:
        self.case_founders(False)

    def case_founders_on(self) -> None:
        self.case_founders(True)

    def case_founders(self, flag: bool) -> None:
        self.harness.account = "founder"
        self.harness.flag(flag)
        page = self.open("/founders#scan")   # "#intake" is sent on to /owner
        self.wait("the founder dashboard", "() => typeof openRecognitionCamera === 'function' && !document.getElementById('dashboard-view')?.classList.contains('hidden')")
        page.evaluate("() => openRecognitionCamera()")
        self.wait("", "() => window.dropRateScanner && window.dropRateScanner.dialog.open")
        # Today's answer a moment after the free card, so the early card has time to be drawn first.
        self.harness.scenario = Scenario(KID_FREE, kid_result(), delay=0.5)
        before = len(self.harness.resolves)
        self.scan(7 + int(flag))
        if flag:
            self.wait("the founder dashboard's early card", "() => window.dropRateScanner.items[0]?.early?.card?.number === 'EB01-003'")
        self.wait("", "() => { const i = window.dropRateScanner.items[0]; return i && i.status !== 'processing'; }")
        call = self.harness.resolves[before]
        # The founder dashboard asks for the early stream exactly when the flag is on, as the owner hub does.
        assert ("text/event-stream" in call["accept"]) is flag and call["streamed"] is flag, call
        item = page.evaluate("() => { const i = window.dropRateScanner.items[0]; return {error: i.error, early: i.early && i.early.card, top: i.candidates?.[0]?.candidate_snapshot?.name}; }")
        assert item["top"] == "Kid & Killer" and not item["error"], item
        self.pass_(f"founders-flag-{'on' if flag else 'off'}")


def main() -> None:
    harness = Harness().start()
    results: list[dict] = []
    failures: list[str] = []
    try:
        with sync_playwright() as playwright:
            for engine in os.getenv("BROWSER_ENGINES", "chromium,webkit").split(","):
                browser = getattr(playwright, engine).launch(headless=True)
                try:
                    for width in (390, 1280):
                        run = Run(harness, browser, engine, width)
                        cases = [run.case_svg_probe, run.case_flag_off, run.case_early, run.case_server_json, run.case_cut_stream,
                                 run.case_founders_off, run.case_founders_on]
                        if not run.mobile:
                            cases += [run.case_owner_single_photo, run.case_owner_batch]
                        for case in cases:
                            name = case.__name__
                            try:
                                case()
                            except Exception as error:   # keep going: one report with every failure
                                failures.append(f"{engine} {width} {name}: {error}")
                                print(f"FAIL {engine} {width} {name}: {error}", flush=True)
                                try:
                                    run.shot(f"FAIL-{name}")
                                except Exception:  # noqa: BLE001
                                    pass
                        results += run.results
                        if run.page:
                            run.page.close()
                finally:
                    browser.close()
    finally:
        harness.stop()
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "results.json").write_text(json.dumps({"results": results, "failures": failures,
                                                  "stubbed": sorted(set(harness.stubbed))}, indent=2))
    if failures:
        raise SystemExit("FAILED:\n" + "\n".join(failures))
    print(f"PASS: {len(results)} early-sheet end-to-end cases on the real pages (owner scanner, single photo, batch, founders)")


if __name__ == "__main__":
    main()
