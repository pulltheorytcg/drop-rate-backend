// Task 17c: scanner pacing, quick match, one paid reading per photo, and the
// honest queue counter. jsdom only; no network.
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const source = fs.readFileSync(path.join(__dirname, '../../backend/app/static/scanner-flow.js'), 'utf8');
const priceSource = fs.readFileSync(path.join(__dirname, '../../backend/app/static/reference-value-display.js'), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));
const settle = async (n = 6) => { for (let i = 0; i < n; i++) await tick(); };
const deferred = () => { let resolve, reject; const promise = new Promise((yes, no) => { resolve = yes; reject = no; }); return {promise, resolve, reject}; };
let checks = 0;

function fixture(request, options = {}) {
  const dom = new JSDOM('<button id="launch">Scan</button>', {url: 'https://example.test', runScripts: 'outside-only', pretendToBeVisual: true});
  const w = dom.window;
  w.HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  w.HTMLDialogElement.prototype.close = function () { this.open = false; };
  w.HTMLMediaElement.prototype.play = async () => {};
  w.URL.createObjectURL = () => 'blob:preview';
  w.URL.revokeObjectURL = () => {};
  w.fetch = async () => ({ok: false});
  // The 429 back-off waits 2 s; run it at once. Every other timer is real.
  const realTimeout = w.setTimeout.bind(w);
  w.setTimeout = (fn, ms, ...rest) => ms === 2000 ? realTimeout(fn, 0) : realTimeout(fn, ms, ...rest);
  w.eval(priceSource); w.eval(source);
  const session = {value: {access_token: 'test-token', user: {id: 'account-a'}}};
  const calls = [];
  const scanner = new w.DropRateScanner.Scanner({role: 'seller', session: () => session.value,
    request: async (url, opts) => { calls.push({url, ...opts, body: opts?.body ? JSON.parse(opts.body) : undefined}); return request(url, opts); },
    afterSave: async () => {}, viewInventory: () => {}, ...options});
  const total = () => scanner.find('.dr-scan-total').textContent;
  const strip = () => scanner.find('.dr-scan-strip').textContent;
  return {w, scanner, calls, total, strip, finish: () => { scanner.destroy(); dom.window.close(); }};
}

const card = (id, name, decision = 'EXACT_CANDIDATE') => ({
  run: {id: 'run-' + id, decision, top_catalogue_id: decision === 'EXACT_CANDIDATE' ? id : null},
  candidates: [{id: 'cand-' + id, catalogue_id: id, rank: 1, source_kind: 'CATALOGUE', market_value_minor: 1500,
    candidate_snapshot: {name, game: 'Pokemon', card_number: '001/100', language: 'English', product_type: 'CARD'}}],
});
const resolves = calls => calls.filter(call => call.url === '/api/v1/recognition/resolve');

(async () => {
  // 1. A new photo never asks for a second paid reading; only "Retry this photo" does.
  {
    let fail = true;
    const f = fixture(async url => {
      if (url !== '/api/v1/recognition/resolve') throw new Error('unexpected ' + url);
      if (fail) { fail = false; return {run: {id: 'run-x', decision: 'FAILED'}, candidates: []}; }
      return card('card-1', 'Pikachu');
    });
    const s = f.scanner;
    await s.recognise('data:image/jpeg;base64,AA==');
    assert.deepEqual(resolves(f.calls)[0].body, {image_data_url: 'data:image/jpeg;base64,AA=='});
    s.openDetails(s.items[0]);
    const retry = [...s.details.querySelectorAll('button')].find(b => b.textContent === 'Retry this photo');
    assert.ok(retry, 'a failed reading offers Retry this photo');
    retry.click(); await settle();
    assert.equal(resolves(f.calls).length, 2);
    assert.equal(resolves(f.calls)[1].body.force_refresh, true, 'the explicit tap pays for a fresh reading');
    assert.equal(s.items[0].status, 'matched');
    f.finish(); checks++;
  }

  // 2. Two at a time by default; the server's value raises it; bad values keep 2; at most 6.
  for (const [settings, expected] of [[undefined, 2], [{scan_settings: {max_concurrent_scans: 4, quick_match: false}}, 4],
    [{scan_settings: {max_concurrent_scans: 'lots'}}, 2], [{max_concurrent_scans: 9}, 6]]) {
    const pending = [];
    const f = fixture(async () => { const d = deferred(); pending.push(d); return d.promise; },
      settings === undefined ? {} : {scanSettings: async () => settings});
    await settle();
    const s = f.scanner;
    const all = Array.from({length: 8}, (_, i) => s.recognise('photo-' + i));
    await settle();
    assert.equal(s.inFlight, expected, 'in flight with ' + JSON.stringify(settings));
    assert.equal(pending.length, expected);
    assert.equal(f.total(), '8 reading · 0 to check · 0 ready', 'queued photos count as reading too');
    while (pending.length) { pending.shift().resolve(card('c', 'Card')); await settle(); }
    await Promise.all(all);
    assert.equal(s.inFlight, 0);
    assert.ok(resolves(f.calls).every(call => !('force_refresh' in call.body)));
    f.finish(); checks++;
  }

  // 3. The server says "too many at once" (429): the photo waits and is sent again.
  {
    let busy = 2;
    const f = fixture(async () => {
      if (busy-- > 0) { const error = new Error('Too many scans'); error.status = 429; throw error; }
      return card('card-2', 'Eevee');
    });
    await f.scanner.recognise('photo');
    assert.equal(resolves(f.calls).length, 3);
    assert.equal(f.scanner.items[0].status, 'matched');
    assert.equal(f.scanner.items[0].error, null);
    f.finish(); checks++;
  }

  // 4. Quick match shown as "checking", nothing selectable; the full reading agrees.
  {
    const full = deferred();
    const f = fixture(async url => {
      if (url === '/api/v1/recognition/quick-match') return {quick_match: {catalogue_id: 'card-3', similarity: 0.97,
        state: 'QUICK_MATCH_CHECKING', confirmed: false, candidate_snapshot: {name: 'Mew', card_number: '151/165'}}};
      return full.promise;
    }, {scanSettings: async () => ({scan_settings: {max_concurrent_scans: 2, quick_match: true}})});
    await settle();
    const s = f.scanner;
    const done = s.recognise('photo'); await settle();
    const item = s.items[0];
    assert.equal(item.status, 'processing');
    assert.match(f.strip(), /Quick match: Mew · 151\/165 · checking/);
    assert.equal(item.selected, null); assert.equal(item.suggested, null);
    assert.equal(s.editable(item), false, 'nothing can be confirmed from a quick match');
    assert.equal(s.ready(item), false);
    assert.equal(f.total(), '1 reading · 0 to check · 0 ready');
    const quickCall = f.calls.find(call => call.url === '/api/v1/recognition/quick-match');
    assert.deepEqual(quickCall.body, {image_data_url: 'photo'});
    full.resolve(card('card-3', 'Mew')); await done; await settle();
    assert.equal(item.quickOutcome, 'confirmed'); assert.equal(item.quickNote, null);
    assert.equal(item.status, 'matched');
    assert.doesNotMatch(f.strip(), /Corrected after full check/);
    f.finish(); checks++;
  }

  // 5. The full reading disagrees: its result replaces the quick match and the seller is told.
  {
    const full = deferred();
    const f = fixture(async url => {
      if (url === '/api/v1/recognition/quick-match') return {quick_match: {catalogue_id: 'card-wrong',
        candidate_snapshot: {name: 'Mew', card_number: '151/165'}}};
      return full.promise;
    }, {scanSettings: async () => ({scan_settings: {quick_match: true}})});
    await settle();
    const s = f.scanner;
    const done = s.recognise('photo'); await settle();
    assert.match(f.strip(), /Quick match: Mew/);
    full.resolve(card('card-right', 'Mewtwo', 'NEEDS_REVIEW')); await done; await settle();
    const item = s.items[0];
    assert.equal(item.suggested.catalogue_id, 'card-right', 'the full result replaces the quick match');
    assert.equal(item.selected, null, 'still the normal review rules: NEEDS_REVIEW is not preselected');
    assert.equal(item.quickOutcome, 'corrected');
    assert.match(f.strip(), /Mewtwo/);
    assert.match(f.strip(), /Corrected after full check/);
    assert.doesNotMatch(f.strip(), /Quick match: Mew/);
    s.openDetails(item);
    assert.match(s.details.textContent, /The quick match \(Mew · 151\/165\) was wrong\. The full check found Mewtwo instead/);
    assert.equal(f.total(), '0 reading · 1 to check · 0 ready');
    f.finish(); checks++;
  }

  // 6. A quick match that arrives after the full reading is ignored; quick match off sends no request.
  {
    const quick = deferred();
    const f = fixture(async url => url === '/api/v1/recognition/quick-match' ? quick.promise : card('card-4', 'Snorlax'),
      {scanSettings: async () => ({scan_settings: {quick_match: true}})});
    await settle();
    await f.scanner.recognise('photo');
    quick.resolve({quick_match: {catalogue_id: 'card-late', candidate_snapshot: {name: 'Late'}}}); await settle();
    assert.equal(f.scanner.items[0].quick, null);
    assert.doesNotMatch(f.strip(), /Late/);
    f.finish();
    const g = fixture(async () => card('card-5', 'Ditto'));
    await g.scanner.recognise('photo');
    assert.equal(g.calls.filter(call => call.url.endsWith('/quick-match')).length, 0);
    g.finish(); checks++;
  }

  // 7. The counter reads the real queue in every mode.
  for (const mode of ['RAW', 'GRADED', 'SEALED', 'COMIC']) {
    const f = fixture(async () => ({}));
    const s = f.scanner; s.setMode(mode);
    s.items.push({id: 'a', status: 'queued', mode, quantity: 1}, {id: 'b', status: 'processing', mode, quantity: 1},
      {id: 'c', status: 'unresolved', mode, quantity: 1}, {id: 'd', status: 'added', mode, quantity: 1, requests: [{}]});
    s.render();
    assert.equal(f.total(), '2 reading · 1 to check · 0 ready · 1 added', mode);
    assert.doesNotMatch(f.total(), /Total|pending|—/);
    f.finish(); checks++;
  }

  await tick();
  console.log('Scanner speed: ' + checks + ' pacing, quick-match, paid-once and counter scenarios passed.');
})().catch(error => { console.error(error); process.exitCode = 1; });
