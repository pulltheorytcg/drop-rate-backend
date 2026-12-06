// Package 24-D part 1: the instant guess on the scan strip. jsdom only; no network.
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const read = name => fs.readFileSync(path.join(__dirname, '../../backend/app/static', name), 'utf8');
const source = read('scanner-flow.js'), instantSource = read('scanner-instant.js'), priceSource = read('reference-value-display.js');
const tick = () => new Promise(resolve => setImmediate(resolve));
const settle = async (n = 6) => { for (let i = 0; i < n; i++) await tick(); };
const deferred = () => { let resolve, reject; const promise = new Promise((yes, no) => { resolve = yes; reject = no; }); return {promise, resolve, reject}; };
let checks = 0;

function fixture(request) {
  const dom = new JSDOM('<button id="launch">Scan</button>', {url: 'https://example.test', runScripts: 'outside-only', pretendToBeVisual: true});
  const w = dom.window;
  w.HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  w.HTMLDialogElement.prototype.close = function () { this.open = false; };
  w.HTMLMediaElement.prototype.play = async () => {};
  w.URL.createObjectURL = () => 'blob:preview';
  w.URL.revokeObjectURL = () => {};
  w.fetch = async () => ({ok: false});
  w.eval(priceSource); w.eval(instantSource); w.eval(source);
  const calls = [];
  const scanner = new w.DropRateScanner.Scanner({role: 'seller', session: () => ({access_token: 't', user: {id: 'account-a'}}),
    request: async (url, opts) => { calls.push({url, body: opts?.body ? JSON.parse(opts.body) : undefined}); return request(url, opts); },
    afterSave: async () => {}, viewInventory: () => {},
    scanSettings: async () => ({scan_settings: {max_concurrent_scans: 2, quick_match: true}})});
  const tile = () => scanner.find('.dr-scan-strip .dr-scan-tile');
  return {w, scanner, calls, tile, strip: () => scanner.find('.dr-scan-strip').textContent,
    finish: () => { scanner.destroy(); dom.window.close(); }};
}

const guess = (extra = {}) => ({quick_match: {source: 'STORED_PICTURE_INDEX', catalogue_id: null, state: 'QUICK_MATCH_CHECKING',
  confirmed: false, certainty: 'QUICK_GUESS', similarity: 0.97, image_url: 'https://images.example/nami.png',
  reference: {provider: 'CardTrader', provider_id: 'ref-1', system_code: 'ONE_PIECE_CARD_GAME', language: 'English'},
  candidate_snapshot: {game: 'One Piece', name: 'Nami', card_number: 'OP01-016', set_name: 'Romance Dawn', language: 'English',
    image_url: 'https://images.example/nami.png', product_type: 'CARD'},
  runners_up: [], ...extra}, reason: 'STRONG_UNIQUE_REFERENCE_MATCH', final: false});
const result = (name, number, extra = {}) => ({
  run: {id: 'run-1', decision: 'NEEDS_REVIEW', top_catalogue_id: null},
  candidates: [{id: 'cand-1', catalogue_id: null, source_kind: 'PROVIDER', provider: 'cardtrader', provider_id: 'ref-1', rank: 1,
    reference_selection: {provider: 'cardtrader', system_code: 'ONE_PIECE_CARD_GAME', language: 'English', provider_id: 'ref-1'},
    candidate_snapshot: {name, game: 'One Piece', card_number: number, language: 'English', product_type: 'CARD'}, ...extra}],
});

(async () => {
  // 1. The guess is shown at once, with its picture, clearly provisional; nothing can be opened or added.
  {
    const full = deferred();
    const f = fixture(async url => url === '/api/v1/recognition/quick-match' ? guess() : full.promise);
    await settle();
    const s = f.scanner;
    const pending = s.recognise('photo'); await settle();
    const item = s.items[0];
    assert.equal(item.status, 'processing');
    assert.match(f.strip(), /Looks like Nami · OP01-016 · checking…/);
    assert.ok(f.tile().classList.contains('provisional'), 'the tile is marked provisional');
    assert.equal(f.tile().disabled, true, 'a provisional tile cannot be opened');
    assert.equal(s.editable(item), false);
    const image = f.tile().querySelector('img');
    assert.equal(image.src, 'https://images.example/nami.png', 'the reference picture of the guess');
    assert.equal(f.tile().querySelector('.dr-scan-capture-label').textContent, 'Checking');
    assert.match(image.alt, /still checking/);
    assert.equal(item.selected, null); assert.equal(item.suggested, null); assert.equal(item.candidates.length, 0);
    assert.equal(s.items.filter(copy => copy.status === 'added').length, 0, 'never added from a guess');
    assert.equal(f.calls.filter(call => /inventory|feedback|materialize/.test(call.url)).length, 0, 'nothing is saved from a guess');
    // The picture cannot load: the seller's own photo comes back, the wording stays.
    image.dispatchEvent(new f.w.Event('error'));
    assert.ok(image.hidden || image.src !== 'https://images.example/nami.png', 'the unloadable picture is not left on the tile');
    assert.match(f.strip(), /Looks like Nami/);

    // 2. The full reading names the same card (same reference row): it simply becomes the result.
    full.resolve(result('Nami', 'OP01-016')); await pending; await settle();
    assert.equal(item.status, 'unresolved', 'the decision is the full reading\'s: still review-only');
    assert.equal(item.quickOutcome, 'confirmed'); assert.equal(item.quickNote, null);
    assert.doesNotMatch(f.strip(), /Looks like|checking…|Corrected/);
    assert.match(f.strip(), /Nami/);
    assert.ok(!f.tile().classList.contains('provisional'));
    assert.equal(item.selected, null, 'a confirmed guess still selects nothing by itself');
    f.finish(); checks++;
  }

  // 3. The full reading finds another card: it replaces the guess and the seller is told.
  {
    const f = fixture(async url => url === '/api/v1/recognition/quick-match' ? guess()
      : result('Sanji', 'OP01-013', {provider_id: 'ref-9'}));
    await settle();
    const s = f.scanner;
    await s.recognise('photo'); await settle();
    const item = s.items[0];
    assert.equal(item.quickOutcome, 'corrected');
    assert.equal(item.suggested.provider_id, 'ref-9');
    assert.doesNotMatch(f.strip(), /Looks like/);
    assert.match(f.strip(), /Sanji/); assert.match(f.strip(), /Corrected after full check/);
    s.openDetails(item);
    assert.match(s.details.textContent, /The quick guess \(Nami · OP01-016\) was not right\. The full check found Sanji instead/);
    f.finish(); checks++;
  }

  // 4. Same card under another reference row or printing (same game and number) counts as the same card.
  {
    const f = fixture(async url => url === '/api/v1/recognition/quick-match' ? guess()
      : result('ナミ', 'op01-016', {provider_id: 'ref-jp', provider: 'TCGdex'}));
    await settle();
    await f.scanner.recognise('photo'); await settle();
    assert.equal(f.scanner.items[0].quickOutcome, 'confirmed');
    f.finish(); checks++;
  }

  // 5. The reading fails: the guess never stands in for a result.
  {
    const f = fixture(async url => { if (url === '/api/v1/recognition/quick-match') return guess(); throw new Error('Network lost'); });
    await settle();
    const s = f.scanner;
    await s.recognise('photo'); await settle();
    const item = s.items[0];
    assert.equal(item.status, 'unresolved'); assert.equal(item.failed, true);
    assert.doesNotMatch(f.strip(), /Looks like/);
    assert.ok(!f.tile().classList.contains('provisional'));
    assert.equal(item.selected, null); assert.equal(item.suggested, null);
    f.finish(); checks++;
  }

  // 6. Unusable or late answers are ignored.
  {
    const I = fixture(async () => ({})).w.DropRateScanInstant;
    assert.equal(I.usable(guess().quick_match), true);
    assert.equal(I.usable({...guess().quick_match, confirmed: true}), false, 'a guess is never "confirmed"');
    assert.equal(I.usable({...guess().quick_match, state: 'FINAL'}), false);
    assert.equal(I.usable({...guess().quick_match, candidate_snapshot: {}}), false);
    assert.equal(I.usable(null), false);
    assert.equal(I.picture({image_url: 'javascript:alert(1)'}), '', 'only https pictures');
    assert.equal(I.picture({image_url: 'http://images.example/a.png'}), '');
    assert.equal(I.numberKey('058/102'), '58'); assert.equal(I.numberKey(' op01-016 '), 'OP01-016');
    assert.equal(I.same(guess().quick_match, {provider: 'CardTrader', provider_id: 'ref-2',
      candidate_snapshot: {game: 'One Piece', card_number: 'OP01-017'}}), false);
    assert.equal(I.same(guess().quick_match, {candidate_snapshot: {game: 'Pokemon', card_number: 'OP01-016'}}), false, 'another game');
    assert.equal(I.same({catalogue_id: 'a', candidate_snapshot: {name: 'Mew'}}, {catalogue_id: 'b', candidate_snapshot: {name: 'Mew'}}), false);
    assert.equal(I.same(guess().quick_match, null), false);
    checks++;
    const quick = deferred();
    const f = fixture(async url => url === '/api/v1/recognition/quick-match' ? quick.promise : result('Usopp', 'OP01-020'));
    await settle();
    await f.scanner.recognise('photo'); await settle();
    quick.resolve(guess()); await settle();
    assert.equal(f.scanner.items[0].quick, null, 'a guess that arrives after the result is ignored');
    assert.doesNotMatch(f.strip(), /Looks like/);
    f.finish(); checks++;
  }

  // 7. Without scanner-instant.js the scanner keeps its older wording (covered in scanner-speed.cjs).
  console.log('Scanner instant guess: ' + checks + ' provisional-chip scenarios passed.');
})().catch(error => { console.error(error); process.exit(1); });
