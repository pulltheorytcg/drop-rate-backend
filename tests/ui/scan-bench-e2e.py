"""Scan bench labelling page, end to end on the real /owner page (mobile redesign, 9 Dec 2026).

Built on the scanner end-to-end harness (scan_e2e_server.py): the real app from create_app(), its real /owner page,
scripts, stylesheets and security headers (the live CSP). Stubbed: the bench's own API answers (queue, photo, stock
pictures, labels, catalogue search), which need a database, plus the page's other loading calls.

Each of WebKit and Chromium, at 375 and 430 wide (portrait phones), walks one founder sitting:
  step A "Which card is it?" -> step B "Which version?" (differing words marked) -> compare view -> "This one"
  -> "Saved" with Undo -> Undo back to the same photo -> a one-version card chosen in one tap -> search with
  "Not in our catalogue" when nothing matches -> close, reload and resume where it stopped -> full-size photo.
At every state: no CSP violation and no page error from the bench, the overlay fills the screen, nothing scrolls
sideways, the bottom bar holds at most three buttons, all on screen and at least 48 px tall, body text at least
16 px and card names at least 18 px. A screenshot of each state is saved (plus step B in light mode) to
SCAN_BENCH_E2E_DIR for the founders to look at.
"""
from __future__ import annotations

import io
import json
import os
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))

from PIL import Image, ImageDraw  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402
from scan_e2e_server import Harness, Stubs  # noqa: E402

OUT = Path(os.getenv("SCAN_BENCH_E2E_DIR", "/tmp/scan-bench-e2e"))
WIDTHS = (375, 430)
HEIGHT = 812
TIMEOUT = 15000
API = "/api/v1/founder/scan-bench"

SEED = """([key, value]) => { try { localStorage.setItem(key, value); } catch (_) {} }"""
WATCH = """() => {
  window.__e2e = {csp: [], events: []};
  for (const name of ['hub:founder-access', 'hub:access-verified', 'hub-session-cleared', 'owner-view-changed'])
    (name === 'hub-session-cleared' ? window : document).addEventListener(name, e => __e2e.events.push(
      `${name}:${JSON.stringify(e.detail && (e.detail.allowed ?? e.detail.access?.business_allowed ?? e.detail.view))}@${Math.round(performance.now())}`));
  document.addEventListener('securitypolicyviolation', e => __e2e.csp.push({directive: e.violatedDirective,
    source: e.sourceFile || '', sample: e.sample || ''}));
}"""


def png(width: int, height: int, colour: str, lines: list[tuple[int, str]]) -> bytes:
    image = Image.new("RGB", (width, height), colour)
    draw = ImageDraw.Draw(image)
    for y, text in lines:
        draw.text((width // 10, y), text, fill="white")
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


def hand_held() -> bytes:
    """A hand-held photo (11 Dec 2026): the card about a third of the frame, cardboard and a hand around it. Each
    game's name and number places are painted one colour on the card, so a close-up cut from the card (not from the
    photo) shows that colour: One Piece name red, number blue; Pokemon name green, number yellow."""
    image = Image.new("RGB", (900, 1200), "#8a7458")             # cardboard
    draw = ImageDraw.Draw(image)
    draw.rectangle([0, 520, 300, 1200], fill="#c99b7a")          # a hand at the left
    draw.rectangle([560, 980, 900, 1200], fill="#c99b7a")        # fingers below the card
    draw.rectangle([40, 60, 260, 200], fill="#5c4a36")           # clutter
    left, top, width = 330, 380, 300
    height = round(width * 88 / 63)
    box = lambda x0, x1, y0, y1: [left + width * x0, top + height * y0, left + width * x1, top + height * y1]  # noqa: E731
    draw.rectangle(box(0, 1, 0, 1), fill="#0b0f18")               # the card, its dark border part of its shape
    draw.rectangle(box(0.02, 0.98, 0.015, 0.985), fill="#20304a")
    draw.rectangle(box(0.15, 0.85, 0.85, 0.92), fill="#d01818")  # One Piece name
    draw.rectangle(box(0.7, 0.97, 0.93, 0.99), fill="#1840d0")   # One Piece number
    draw.rectangle(box(0.04, 0.7, 0.02, 0.11), fill="#18a018")   # Pokemon name
    draw.rectangle(box(0.04, 0.42, 0.9, 0.99), fill="#e0c020")   # Pokemon number
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


PHOTO = hand_held()
STOCK = {name: png(630, 880, colour, [(60, name), (800, name)])
         for name, colour in (("u1", "#24406b"), ("u2", "#6b2440"), ("u3", "#2b6b24"), ("n1", "#6b5a24"), ("c1", "#a04010"))}


def printing(pid: str, set_code: str, set_name: str, label: str, language: str = "English") -> dict:
    return {"candidate_id": pid, "set_code": set_code, "set_name": set_name, "version": None, "finish": None,
            "language": language, "printing_label": label, "image_url": f"{API}/candidate-image/RUN/{pid}"}


SCANS = [
    {"run_id": "11111111-1111-4111-8111-000000000001", "queue_reason": "UNLABELLED", "cards": [
        {"game": "ONE_PIECE_CARD", "card_number": "OP05-067", "name": "Usopp", "printings": [
            printing("u1", "OP05", "Awakening of the New Era", "Base"),
            printing("u2", "OP05", "Awakening of the New Era", "Parallel (alt art)"),
            printing("u3", "ST18", "Starter Deck 18", "Reprint – Starter Deck 18", "Japanese")]},
        {"game": "ONE_PIECE_CARD", "card_number": "OP05-068", "name": "Nami", "printings": [
            printing("n1", "OP05", "Awakening of the New Era", "Base")]}]},
    {"run_id": "11111111-1111-4111-8111-000000000002", "queue_reason": "UNLABELLED", "cards": [
        {"game": "POKEMON_TCG", "card_number": "006/165", "name": "Charizard ex", "printings": [
            printing("c1", "MEW", "151", "Base")]}]},
    {"run_id": "11111111-1111-4111-8111-000000000003", "queue_reason": "SELLER_RECHECK", "cards": []},
]


class Bench:
    """The bench's server side, in memory: queue (skip and labelled scans left out, like the real one), labels."""

    def __init__(self) -> None:
        self.labels: list[dict] = []

    def reset(self) -> None:
        self.labels.clear()

    def current(self) -> list[dict]:
        """Like tcg.recognition_bench_label_current: not superseded, and never a withdrawal."""
        superseded = {l.get("supersedes_label_id") for l in self.labels}
        return [l for l in self.labels if l["id"] not in superseded and l["level"] != "WITHDRAWN"]

    def labelled(self) -> set[str]:
        return {l["run_id"] for l in self.current()}

    def queue(self, query: str) -> dict:
        skip = set(filter(None, parse_qs(query).get("skip", [""])[0].split(",")))
        done = self.labelled()
        open_ = [s for s in SCANS if s["run_id"] not in done and s["run_id"] not in skip]
        groups: dict[str, int] = {}
        for scan in open_:
            groups[scan["queue_reason"]] = groups.get(scan["queue_reason"], 0) + 1
        items = []
        for scan in open_[:3]:
            cards = json.loads(json.dumps(scan["cards"]).replace("RUN", scan["run_id"]))
            items.append({"run_id": scan["run_id"], "queue_reason": scan["queue_reason"],
                          "photo_url": f"{API}/photo/{scan['run_id']}", "cards": cards})
        return {"items": items, "remaining": len(open_), "remaining_by_group": groups, "done": len(done),
                "labelled": {}, "disputed": 0, "blind": True}

    def label(self, body: dict) -> dict:
        record = {**body, "id": f"L{len(self.labels) + 1}"}
        self.labels.append(record)
        return {"label_id": record["id"], "labelled_at": "2026-12-09T12:00:00Z"}

    def withdraw(self, body: dict) -> tuple[int, dict]:
        mine = [l for l in self.current() if l["run_id"] == body["run_id"]]
        if not mine:
            return 404, {"detail": "No label of yours to withdraw for this scan"}
        if body.get("label_id") and mine[-1]["id"] != body["label_id"]:
            return 409, {"detail": "That label was already replaced"}
        record = {"run_id": body["run_id"], "level": "WITHDRAWN", "supersedes_label_id": mine[-1]["id"],
                  "id": f"W{len(self.labels) + 1}"}
        self.labels.append(record)
        return 200, {"label_id": record["id"], "withdrawn_label_id": mine[-1]["id"], "withdrawn_level": mine[-1]["level"]}


class BenchStubs:
    """ASGI: the bench's API paths answered from Bench; everything else to the harness (real app + its stubs)."""

    def __init__(self, inner: Stubs, bench: Bench) -> None:
        self.inner, self.bench = inner, bench

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if scope["type"] != "http" or not (path.startswith(API + "/") or path == "/api/v1/catalogue/search"):
            return await self.inner(scope, receive, send)
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if message["type"] != "http.request" or not message.get("more_body"):
                break
        query = scope.get("query_string", b"").decode()
        content_type, payload, status = "application/json", None, 200
        if path == f"{API}/queue":
            payload = json.dumps(self.bench.queue(query)).encode()
        elif path == f"{API}/label" and scope["method"] == "POST":
            payload = json.dumps(self.bench.label(json.loads(body))).encode()
        elif path == f"{API}/withdraw" and scope["method"] == "POST":
            status, answer = self.bench.withdraw(json.loads(body))
            payload = json.dumps(answer).encode()
        elif path.startswith(f"{API}/photo/"):
            content_type, payload = "image/png", PHOTO
        elif path.startswith(f"{API}/candidate-image/"):
            content_type, payload = "image/png", STOCK.get(path.rsplit("/", 1)[-1], STOCK["u1"])
        elif path == "/api/v1/catalogue/search":
            q = parse_qs(query).get("q", [""])[0]
            items = [] if "zzz" in q else [{"id": "c0000000-0000-4000-8000-000000000001", "card_number": "OP01-024",
                                              "name": "Monkey.D.Luffy", "set_name": "Romance Dawn", "language": "English"}]
            payload = json.dumps({"items": items}).encode()
        else:
            payload = json.dumps({}).encode()
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", content_type.encode()), (b"content-length", str(len(payload)).encode()),
                                (b"cache-control", b"no-store")]})
        await send({"type": "http.response.body", "body": payload})


class BenchHarness(Harness):
    def __init__(self) -> None:
        super().__init__()
        self.bench = Bench()
        self.account = "founder"

    def build(self):
        return BenchStubs(super().build(), self.bench)


LAYOUT = """() => {
  const bench = document.querySelector('.dr-bench[aria-label="Scan bench"]');
  const r = el => { const b = el.getBoundingClientRect(); return {x: b.x, y: b.y, w: b.width, h: b.height, bottom: b.bottom, right: b.right}; };
  const size = sel => { const el = bench.querySelector(sel); return el ? parseFloat(getComputedStyle(el).fontSize) : null; };
  const visible = [...bench.querySelectorAll(':scope > .dr-bench-bar button')].filter(b => !b.hidden && b.offsetParent !== null);
  return {
    bench: r(bench), position: getComputedStyle(bench).position,
    bar: visible.map(b => ({text: b.textContent, ...r(b)})),
    sideways: Math.max(bench.scrollWidth, bench.querySelector('.dr-bench-body').scrollWidth) - bench.clientWidth,
    body: size('.dr-bench-body'), cardName: size('.dr-bench-card-name'), fact: size('.dr-bench-fact'),
    styles: document.querySelectorAll('style, [style]').length,
    csp: window.__e2e ? __e2e.csp : [],
    viewport: {w: innerWidth, h: innerHeight},
  };
}"""


class Run:
    def __init__(self, harness: BenchHarness, browser, engine: str, width: int) -> None:
        self.harness, self.browser, self.engine, self.width = harness, browser, engine, width
        self.page = None
        self.errors: list[str] = []
        self.console: list[str] = []
        self.shots: list[str] = []

    def open(self, colour_scheme: str = "dark"):
        from scan_e2e_server import token  # noqa: PLC0415
        import time  # noqa: PLC0415
        if self.page:
            self.page.context.close()
        session = {"access_token": token(int(time.time()) + 6 * 3600), "refresh_token": "e2e-refresh",
                   "token_type": "bearer", "user": {"id": "00000000-0000-4000-8000-00000000e2e1", "email": "seller@example.test"}}
        context = self.browser.new_context(viewport={"width": self.width, "height": HEIGHT}, has_touch=True,
                                           color_scheme=colour_scheme)
        context.add_init_script(f"({SEED})({json.dumps(['drop_rate_hub_session_device', json.dumps({'saved_at': int(time.time() * 1000), 'session': session})])})")
        context.add_init_script(f"({WATCH})()")
        page = context.new_page()
        page.set_default_timeout(TIMEOUT)
        page.on("pageerror", lambda error: self.errors.append(f"{error.message} | {error.stack or ''}"))
        page.on("console", lambda m: self.console.append(f"{m.type}: {m.text}"[:300]) if m.type in ("error", "warning") else None)
        page.on("requestfailed", lambda r: self.console.append(f"request failed: {r.url} {r.failure}"[:300]))
        page.on("response", lambda r: self.console.append(f"HTTP {r.status} {r.url}"[:300]) if r.status >= 400 else None)
        page.goto(self.harness.origin + "/owner#founders")
        self.page = page
        self.wait("the founders panel", "() => { const p = document.querySelector('[aria-label=\"Scan bench labelling\"]'); return p && !p.hidden; }")
        return page

    def wait(self, step: str, script: str) -> None:
        try:
            self.page.wait_for_function(script)
        except Exception as error:
            try:
                state = self.page.evaluate("""() => ({url: location.href, title: document.title,
                  panel: (() => { const p = document.querySelector('[aria-label="Scan bench labelling"]'); return p ? (p.hidden ? 'hidden' : 'shown') : 'missing'; })(),
                  sections: [...document.querySelectorAll('section[id], [data-tab], [role=tabpanel]')].slice(0, 12).map(s => `${s.id || s.dataset.tab || s.getAttribute('aria-label')}:${s.hidden ? 'h' : 'v'}`),
                  groups: !!document.querySelector('#business-content .founder-control-groups'),
                  businessContent: !!document.querySelector('#business-content'),
                  founderPanels: [...document.querySelectorAll('.founder-control-group[aria-label]')].map(s => s.getAttribute('aria-label')),
                  events: window.__e2e ? __e2e.events : null,
                  scripts: performance.getEntriesByType('resource').filter(r => /founder-(scan-bench|dashboard)/.test(r.name)).map(r => `${r.name.split('/').pop()}:${r.responseStatus ?? ''}`),
                  apiType: typeof apiRequest,
                  accountsMessage: document.getElementById('accounts-message')?.textContent || '',
                  text: document.body.innerText.slice(0, 200)})""")
            except Exception as inner:  # noqa: BLE001
                state = f"could not read page: {type(inner).__name__}"
            raise AssertionError(f"waiting for {step}: {type(error).__name__}; page {state}; stubbed {[x for x in self.harness.stubbed if 'access' in x or 'auth' in x][-8:]}; errors {self.errors[:5]}; console {self.console[:15]}") from None

    def click(self, step: str, selector: str, text: str | None = None) -> None:
        locator = self.page.locator(selector)
        if text is not None:
            locator = locator.filter(has_text=text)
        try:
            locator.first.click()
        except Exception as error:
            raise AssertionError(f"{step}: could not tap {selector} {text or ''}: {type(error).__name__}") from None

    def shot(self, name: str) -> None:
        OUT.mkdir(parents=True, exist_ok=True)
        before = self.page.evaluate("() => (window.__e2e ? __e2e.csp.length : 0)")
        file = OUT / f"{self.engine}-{self.width}-{name}.png"
        self.page.screenshot(path=str(file), caret="initial")
        self.page.wait_for_timeout(300)
        # Playwright's WebKit screenshotter injects its own <style>, which the CSP refuses: not the page's fault.
        self.page.evaluate("n => { if (window.__e2e) __e2e.csp.length = n; }", before)
        self.shots.append(file.name)

    def check(self, state: str, *, bar_count: int | None = None) -> dict:
        layout = self.page.evaluate(LAYOUT)
        problems = []
        b, v = layout["bench"], layout["viewport"]
        if layout["position"] != "fixed" or abs(b["x"]) > 1 or abs(b["y"]) > 1 or abs(b["w"] - v["w"]) > 1 or abs(b["h"] - v["h"]) > 1:
            problems.append(f"overlay is not full screen: {b} in {v}")
        if layout["sideways"] > 1:
            problems.append(f"scrolls sideways by {layout['sideways']} px")
        if len(layout["bar"]) > 3 or (bar_count is not None and len(layout["bar"]) != bar_count):
            problems.append(f"bottom bar: {[x['text'] for x in layout['bar']]}")
        for button in layout["bar"]:
            if button["h"] < 48 or button["bottom"] > v["h"] + 0.5 or button["right"] > v["w"] + 0.5 or button["x"] < -0.5:
                problems.append(f"bar button off screen or under 48 px: {button}")
        if layout["body"] is not None and layout["body"] < 16:
            problems.append(f"body text {layout['body']} px")
        if layout["cardName"] is not None and layout["cardName"] < 18:
            problems.append(f"card names {layout['cardName']} px")
        if layout["fact"] is not None and layout["fact"] < 16:
            problems.append(f"version facts {layout['fact']} px")
        if layout["styles"]:
            problems.append(f"{layout['styles']} style element(s) or attribute(s)")
        if layout["csp"]:
            problems.append(f"CSP violations: {layout['csp']}")
        bench_errors = [e for e in self.errors if "founder-scan-bench" in e]
        if bench_errors:
            problems.append(f"page errors from the bench: {bench_errors}")
        if problems:
            raise AssertionError(f"{state}: " + "; ".join(problems))
        return layout

    def closeups(self, game: str, *, name: tuple, number: tuple) -> None:
        """Each close-up's middle is the colour painted at that game's place on the card; the zoom hint is hidden.

        Read until the close-ups settle (up to 5 s): WebKit can report a crop's pixels while its picture is still
        being swapped in, which once read a half-drawn crop (11 Dec). A wrong close-up that stays still fails."""
        near = lambda a, b: all(abs(x - y) <= 40 for x, y in zip(a, b))  # noqa: E731
        for _ in range(25):
            seen = self.read_closeups()
            if seen["shown"] and not seen["hint"] and near(seen["name"], name) and near(seen["number"], number):
                break
            self.page.wait_for_timeout(200)
        assert seen["shown"] and not seen["hint"], f"{game}: close-ups not shown: {seen}"
        assert near(seen["name"], name), f"{game}: the name close-up is not from the card: {seen}"
        assert near(seen["number"], number), f"{game}: the number close-up is not from the card: {seen}"

    def read_closeups(self) -> dict:
        return self.page.evaluate("""() => {
          const mean = img => { const c = document.createElement('canvas'); c.width = img.naturalWidth; c.height = img.naturalHeight;
            const x = c.getContext('2d'); x.drawImage(img, 0, 0);
            const d = x.getImageData(Math.floor(c.width * 0.3), Math.floor(c.height * 0.3), Math.max(1, Math.floor(c.width * 0.4)),
                                     Math.max(1, Math.floor(c.height * 0.4))).data;
            const s = [0, 0, 0]; for (let i = 0; i < d.length; i += 4) { s[0] += d[i]; s[1] += d[i + 1]; s[2] += d[i + 2]; }
            const n = d.length / 4; return s.map(v => Math.round(v / n)); };
          return {name: mean(document.querySelector('.dr-bench-crop-name')),
                  number: mean(document.querySelector('.dr-bench-crop-number')),
                  shown: !document.querySelector('.dr-bench-crops').hidden,
                  hint: !document.querySelector('.dr-bench-zoom-hint').hidden};
        }""")

    def text(self) -> str:
        return self.page.evaluate("() => document.querySelector('.dr-bench[aria-label=\"Scan bench\"]').innerText")

    def sitting(self) -> None:
        bench = self.harness.bench
        bench.reset()
        page = self.open()
        self.click("open", ".dr-bench-start")
        self.wait("step A", "() => document.querySelectorAll('.dr-bench-card-row').length === 2")
        self.wait("the photo and pictures", "() => [...document.querySelectorAll('.dr-bench-photo, .dr-bench-card-row img')].every(i => i.complete && i.naturalWidth > 0)")
        self.wait("the close-ups", "() => [...document.querySelectorAll('.dr-bench-crop')].every(i => i.getAttribute('src') && i.complete && i.naturalWidth > 0)")
        self.check("step A", bar_count=2)
        # The close-ups are cut from the card, not the photo: One Piece name red, number blue (hand-held fixture).
        self.closeups("One Piece", name=(208, 24, 24), number=(24, 64, 208))
        header = page.evaluate("() => document.querySelector('.dr-bench-progress').textContent")
        assert header == "1 to settle · 2 new", f"header: {header}"
        assert "Which card is it?" in self.text()
        self.shot("1-step-a")
        self.click("info", '.dr-bench-top [aria-label="Info"]')
        assert "Never-labelled scans come first" in self.text()
        self.shot("2-info")
        self.click("info off", '.dr-bench-top [aria-label="Info"]')

        # Step A: tapping a stock picture opens the compare view; it never labels (Plan spec 4). Nami has one
        # version, which is where a picture tap used to save a label at once.
        for name in ("Nami", "Usopp"):
            self.click(f"step A picture ({name})", f'.dr-bench-card-row:has(.dr-bench-card-name:text-is("{name}")) .dr-bench-card-pic')
            self.wait(f"step A compare ({name})", "() => !document.querySelector('.dr-bench-compare').hidden && [...document.querySelectorAll('.dr-bench-compare img')].every(i => i.complete && i.naturalWidth > 0)")
            page.wait_for_timeout(400)
            assert not bench.labels, f"a step A picture tap must not label: {bench.labels}"
            if name == "Nami":
                self.shot("1b-step-a-compare")
            self.click(f"compare back ({name})", ".dr-bench-compare button", "Back")
            self.wait("compare closed", "() => document.querySelector('.dr-bench-compare').hidden")
        assert "Which card is it?" in self.text()

        self.click("step A -> B", ".dr-bench-card-row .dr-bench-card-choose", "Usopp")
        self.wait("step B", "() => document.querySelectorAll('.dr-bench-version').length === 3")
        self.wait("version pictures", "() => [...document.querySelectorAll('.dr-bench-version img')].every(i => i.complete && i.naturalWidth > 0)")
        self.check("step B", bar_count=3)
        marks = page.evaluate("() => [...document.querySelectorAll('.dr-bench-version:nth-child(3) mark')].map(m => m.textContent)")
        assert marks == ["Reprint", "ST18 · Starter Deck 18", "Japanese"], marks
        self.shot("3-step-b")

        self.click("compare", ".dr-bench-version:nth-child(2) .dr-bench-version-pic")
        self.wait("compare", "() => !document.querySelector('.dr-bench-compare').hidden && [...document.querySelectorAll('.dr-bench-compare img')].every(i => i.complete && i.naturalWidth > 0)")
        page.wait_for_timeout(400)
        assert not bench.labels, "a step B picture tap must not label"
        self.shot("4-compare")
        self.click("this one", ".dr-bench-compare button", "This one")
        self.wait("saved", "() => !document.querySelector('.dr-bench-toast').hidden && document.querySelectorAll('.dr-bench-version').length === 1")
        self.wait("label stored", "() => true")
        page.wait_for_timeout(300)
        assert [(l["run_id"][-1], l["level"], l.get("candidate_id")) for l in bench.labels] == [("1", "PRINTING", "u2")], bench.labels
        header = page.evaluate("() => document.querySelector('.dr-bench-progress').textContent")
        assert header == "1 to settle · 1 new", f"after a label: {header}"
        self.check("saved with undo", bar_count=3)
        self.shot("5-saved-undo")

        # Undo withdraws the label on the server at once (an appended WITHDRAWN row), and the count goes back.
        self.click("undo", ".dr-bench-toast-undo")
        self.wait("back on the first photo", "() => document.querySelectorAll('.dr-bench-card-row').length === 2")
        self.wait("undo saved", "() => true")
        for _ in range(20):
            if bench.labels and bench.labels[-1]["level"] == "WITHDRAWN":
                break
            page.wait_for_timeout(100)
        assert [(l["level"], l.get("supersedes_label_id")) for l in bench.labels] == [("PRINTING", None), ("WITHDRAWN", "L1")], bench.labels
        assert bench.labelled() == set(), "after Undo the scan has no current label"
        header = page.evaluate("() => document.querySelector('.dr-bench-progress').textContent")
        assert header == "1 to settle · 2 new", f"the count must go back on Undo: {header}"
        self.check("after undo", bar_count=2)
        self.shot("6-after-undo")
        self.click("one-version card", ".dr-bench-card-row .dr-bench-card-choose", "Nami")
        self.wait("next photo", "() => document.querySelectorAll('.dr-bench-version').length === 1")
        page.wait_for_timeout(300)
        last = bench.labels[-1]
        assert (last["level"], last.get("candidate_id"), last.get("supersedes_label_id")) == ("PRINTING", "n1", "W2"), last

        self.click("search", ".dr-bench-bar button", "None of these")
        self.page.locator(".dr-bench-search").fill("zzz")
        self.wait("nothing matches", "() => !document.querySelector('.dr-bench-nic').hidden")
        self.shot("7-search-nothing")
        self.page.locator(".dr-bench-search").fill("Luffy")
        self.wait("search results", "() => document.querySelectorAll('.dr-bench-result').length >= 2")
        self.shot("8-search-results")
        self.click("back from search", ".dr-bench-sheet button", "Back to the photo")

        # Resume: close, reload, open again: the first photo is done, the second comes back.
        self.click("close", '.dr-bench-top [aria-label="Close"]')
        page = self.open()
        # Reopen from the direct entry: "Train the scanner" in More (founders only), not the founders page.
        self.wait("the More entry", "() => !!document.querySelector('#owner-view-more .dr-bench-more-entry button')")
        entry = page.locator("#owner-view-more .dr-bench-more-entry button")
        assert entry.count() == 1 and "Train the scanner" in entry.text_content(), "no Train the scanner entry in More"
        entry.dispatch_event("click")
        self.wait("resumed", "() => document.querySelectorAll('.dr-bench-version').length === 1")
        header = page.evaluate("() => document.querySelector('.dr-bench-progress').textContent")
        assert header == "1 to settle · 1 new", f"resume header: {header}"
        assert "Charizard ex" in self.text()
        self.check("resumed", bar_count=3)
        self.wait("the close-ups", "() => [...document.querySelectorAll('.dr-bench-crop')].every(i => i.getAttribute('src') && i.complete && i.naturalWidth > 0)")
        self.closeups("Pokemon", name=(24, 160, 24), number=(224, 192, 32))
        self.shot("9-resumed")

        self.wait("the photo", "() => { const i = document.querySelector('.dr-bench-photo'); return i && i.complete && i.naturalWidth > 0; }")
        self.click("full-size photo", ".dr-bench-photo")
        self.wait("viewer", "() => !document.querySelector('.dr-bench-viewer').hidden")
        self.shot("10-photo-full-size")
        self.click("close viewer", ".dr-bench-viewer")

        if self.width == WIDTHS[0]:
            # Light mode, for legibility.
            bench.reset()
            self.open("light")
            self.click("open", ".dr-bench-start")
            self.click("step A -> B", ".dr-bench-card-row .dr-bench-card-choose", "Usopp")
            self.wait("step B", "() => [...document.querySelectorAll('.dr-bench-version img')].length === 3 && [...document.querySelectorAll('.dr-bench-version img')].every(i => i.complete && i.naturalWidth > 0)")
            self.check("light step B", bar_count=3)
            self.shot("11-step-b-light")
        print(f"PASS {self.engine} {self.width}: {len(self.shots)} states", flush=True)


def main() -> None:
    harness = BenchHarness().start()
    failures: list[str] = []
    shots: list[str] = []
    try:
        with sync_playwright() as playwright:
            for engine in os.getenv("BROWSER_ENGINES", "webkit,chromium").split(","):
                browser = getattr(playwright, engine).launch(headless=True)
                try:
                    for width in WIDTHS:
                        run = Run(harness, browser, engine, width)
                        try:
                            run.sitting()
                        except Exception as error:   # one report with every failure
                            failures.append(f"{engine} {width}: {error}")
                            print(f"FAIL {engine} {width}: {error}", flush=True)
                            try:
                                run.shot("FAIL")
                            except Exception:  # noqa: BLE001
                                pass
                        shots += run.shots
                finally:
                    browser.close()
    finally:
        harness.stop()
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "results.json").write_text(json.dumps({"failures": failures, "screenshots": shots}, indent=2))
    if failures:
        raise SystemExit("FAILED:\n" + "\n".join(failures))
    print(f"PASS: scan bench end to end, WebKit and Chromium at {WIDTHS}, {len(shots)} screenshots in {OUT}")


if __name__ == "__main__":
    main()
