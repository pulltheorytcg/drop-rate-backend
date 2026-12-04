// Package 24-D part 3: the progressive result (resolve-stream) and the wording
// for a recognition-service limit. jsdom only; no network; no real waiting
// (the one timer the code uses is replaced by an immediate one).
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const read = name => fs.readFileSync(path.join(__dirname, '../../backend/app/static', name), 'utf8');
const source = read('scanner-flow.js'), instantSource = read('scanner-instant.js'), streamSource = read('scanner-stream.js'),
  priceSource = read('reference-value-display.js');
const tick = () => new Promise(resolve => setImmediate(resolve));
const settle = async (n = 8) => { for (let i = 0; i < n; i++) await tick(); };
// Wait for something that needs a (zero-length) timer to fire; bounded, so a bug fails instead of hanging.
const until = async (done, what) => { for (let i = 0; i < 5000 && !done(); i++) await tick(); assert.ok(done(), what); };
const STREAM = '/api/v1/recognition/resolve-stream', RESOLVE = '/api/v1/recognition/resolve', QUICK = '/api/v1/recognition/quick-match';
const PAUSED = 'Scanning is paused: our recognition service has reached its limit. Your photo is saved; try again shortly.';
let checks = 0;

/* A streamed HTTP answer the test feeds line by line. */
function streamed(status = 200) {
  const queue = []; let waiting = null;
  const push = value => { if (waiting) { const deliver = waiting; waiting = null; deliver(value); } else queue.push(value); };
  const reader = {read: () => new Promise((resolve, reject) => {
    const deliver = value => value.error ? reject(value.error) : resolve(value);
    if (queue.length) deliver(queue.shift()); else waiting = deliver;
  })};
  const raw = text => push({done: false, value: new TextEncoder().encode(text)});
  return {response: {ok: status >= 200 && status < 300, status, body: {getReader: () => reader},
      json: async () => ({detail: 'Too many scans are being read at once. This one will start in a moment.'})},
    raw, send: event => raw(JSON.stringify(event) + '\n'), end: () => push({done: true}),
    cut: () => push({error: new TypeError('network error')})};
}

function fixture({request = async () => ({}), fetcher, settings = {}, withStream = true, withInstant = true} = {}) {
  const dom = new JSDOM('<button id="launch">Scan</button>', {url: 'https://example.test', runScripts: 'outside-only', pretendToBeVisual: true});
  const w = dom.window;
  w.HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  w.HTMLDialogElement.prototype.close = function () { this.open = false; };
  w.HTMLMediaElement.prototype.play = async () => {};
  w.URL.createObjectURL = () => 'blob:preview';
  w.URL.revokeObjectURL = () => {};
  w.TextDecoder = TextDecoder;
  const fetches = [], calls = [];
  w.fetch = async (url, options) => { fetches.push({url, options, body: options?.body ? JSON.parse(options.body) : undefined}); return fetcher(url, options); };
  w.eval(priceSource); if (withInstant) w.eval(instantSource); if (withStream) w.eval(streamSource); w.eval(source);
  // The two "wait and ask again" pauses (1.5 s while a run is being stored,
  // 2 s for a free reading slot) are made immediate; every other timer (the
  // scan's own deadline among them) keeps its length.
  const realTimeout = w.setTimeout.bind(w);
  w.setTimeout = (callback, ms, ...rest) => realTimeout(callback, ms === 1500 || ms === 2000 ? 0 : ms, ...rest);
  const scanner = new w.DropRateScanner.Scanner({role: 'seller', session: () => ({access_token: 'token-1', user: {id: 'account-a'}}),
    request: async (url, opts) => { calls.push({url, body: opts?.body ? JSON.parse(opts.body) : undefined}); return request(url, opts); },
    afterSave: async () => {}, viewInventory: () => {},
    scanSettings: async () => ({scan_settings: {max_concurrent_scans: 2, quick_match: false, resolve_stream: true, ...settings}})});
  const tile = () => scanner.find('.dr-scan-strip .dr-scan-tile');
  return {w, scanner, calls, fetches, tile, strip: () => scanner.find('.dr-scan-strip').textContent,
    resolves: () => calls.filter(call => call.url === RESOLVE), streams: () => fetches.filter(call => call.url === STREAM),
    finish: () => { scanner.destroy(); dom.window.close(); }};
}

const suggestion = (name = 'Nami', number = 'OP01-016', extra = {}) => ({event: 'suggestion', quick_match: {
  state: 'QUICK_MATCH_CHECKING', confirmed: false, source: 'READING', catalogue_id: null, system_code: 'ONE_PIECE_CARD_GAME',
  reference: {provider: 'cardtrader', provider_id: 'ref-1'}, image_url: 'https://images.example/nami.png',
  candidate_snapshot: {name, card_number: number, game: 'One Piece', set_name: 'Romance Dawn', language: 'English'}, ...extra}});
const result = (name, number, extra = {}, run = {}) => ({
  run: {id: 'run-1', decision: 'NEEDS_REVIEW', top_catalogue_id: null, ...run},
  candidates: [{id: 'cand-1', catalogue_id: null, source_kind: 'PROVIDER', provider: 'cardtrader', provider_id: 'ref-1', rank: 1,
    candidate_snapshot: {name, game: 'One Piece', card_number: number, language: 'English', product_type: 'CARD'}, ...extra}],
});
const failedRun = code => ({run: {id: 'run-f', status: 'FAILED', decision: 'FAILED', error_code: code,
  error_detail: code === 'VISION_QUOTA_EXHAUSTED' ? PAUSED : 'x'}, candidates: []});
const final = value => ({event: 'final', ok: true, run_id: value.run.id, result: value});
const httpError = (status, message) => Object.assign(new Error(message), {status});

(async () => {
  // 1. Progressive result: the suggestion appears as soon as it is known, provisional; the final line is the result.
  {
    const wire = streamed();
    const f = fixture({fetcher: async () => wire.response});
    await settle();
    const s = f.scanner;
    const pending = s.recognise('photo'); await settle();
    const item = s.items[0];
    assert.equal(f.streams().length, 1); assert.equal(f.resolves().length, 0, 'one request, to the stream');
    assert.equal(f.streams()[0].options.headers.Authorization, 'Bearer token-1');
    assert.deepEqual(Object.keys(f.streams()[0].body), ['image_data_url']);
    assert.equal(f.streams()[0].options.method, 'POST');

    wire.send({event: 'reading', name: 'Nami', card_number: 'OP01-016'}); await settle();
    assert.equal(item.status, 'processing'); assert.doesNotMatch(f.strip(), /Looks like/, 'a reading alone suggests nothing');

    wire.send(suggestion()); await settle();
    assert.equal(item.status, 'processing', 'still being checked');
    assert.match(f.strip(), /Looks like Nami · OP01-016 · checking…/);
    assert.ok(f.tile().classList.contains('provisional')); assert.equal(f.tile().disabled, true, 'cannot be opened');
    assert.equal(f.tile().querySelector('img').src, 'https://images.example/nami.png');
    assert.equal(f.tile().querySelector('.dr-scan-capture-label').textContent, 'Checking');
    assert.equal(s.editable(item), false);
    assert.equal(item.selected, null); assert.equal(item.suggested, null); assert.equal(item.candidates.length, 0);
    assert.ok(!item.run, 'no run until the final line');
    assert.equal(f.calls.filter(call => /inventory|feedback|materialize/.test(call.url)).length, 0, 'nothing is saved from a suggestion');

    wire.send(final(result('Nami', 'OP01-016'))); wire.end(); await pending; await settle();
    assert.equal(item.status, 'unresolved', 'review-only, as the run says');
    assert.equal(item.run.id, 'run-1'); assert.equal(item.suggested.provider_id, 'ref-1');
    assert.equal(item.quickOutcome, 'confirmed'); assert.equal(item.selected, null, 'a suggestion never selects');
    assert.doesNotMatch(f.strip(), /Looks like|checking…/); assert.ok(!f.tile().classList.contains('provisional'));
    assert.equal(f.resolves().length, 0);
    f.finish(); checks++;
  }

  // 2. Lines split across network chunks, an unknown event and a broken line are all tolerated.
  {
    const wire = streamed();
    const f = fixture({fetcher: async () => wire.response});
    await settle();
    const pending = f.scanner.recognise('photo'); await settle();
    const line = JSON.stringify(suggestion('Sanji', 'OP01-013'));
    wire.raw(line.slice(0, 25)); await settle();
    assert.doesNotMatch(f.strip(), /Looks like/);
    wire.raw(line.slice(25) + '\n{"event":"something-new"}\nnot json\n'); await settle();
    assert.match(f.strip(), /Looks like Sanji · OP01-013 · checking…/);
    wire.raw(JSON.stringify(final(result('Sanji', 'OP01-013')))); wire.end(); await pending; await settle();   // no trailing newline
    assert.equal(f.scanner.items[0].run.id, 'run-1'); assert.equal(f.scanner.items[0].quickOutcome, 'confirmed');
    f.finish(); checks++;
  }

  // 3. The final result names another card: it replaces the suggestion and says so.
  {
    const wire = streamed();
    const f = fixture({fetcher: async () => wire.response});
    await settle();
    const pending = f.scanner.recognise('photo'); await settle();
    wire.send(suggestion()); await settle();
    wire.send(final(result('Sanji', 'OP01-013', {provider_id: 'ref-9'}))); wire.end(); await pending; await settle();
    const item = f.scanner.items[0];
    assert.equal(item.quickOutcome, 'corrected'); assert.equal(item.suggested.provider_id, 'ref-9');
    assert.match(f.strip(), /Sanji/); assert.doesNotMatch(f.strip(), /Looks like/);
    f.finish(); checks++;
  }

  // 4. The scan failed after the suggestion: a plain reason, and the suggestion does not stand in for a result.
  {
    const wire = streamed();
    const f = fixture({fetcher: async () => wire.response});
    await settle();
    const pending = f.scanner.recognise('photo'); await settle();
    wire.send(suggestion()); await settle();
    wire.send({event: 'final', ok: false, run_id: 'run-1', retry: true,
      reason: 'We could not finish checking this photo. Nothing was added. Retry this photo.'}); wire.end();
    await pending; await settle();
    const item = f.scanner.items[0];
    assert.equal(item.failed, true); assert.equal(item.status, 'unresolved');
    assert.equal(item.error, 'We could not finish checking this photo. Nothing was added. Retry this photo.');
    assert.equal(item.selected, null); assert.equal(item.suggested, null);
    assert.doesNotMatch(f.strip(), /Looks like/); assert.ok(!f.tile().classList.contains('provisional'));
    assert.equal(f.resolves().length, 0, 'the server said it failed: no silent second request');
    assert.equal(item.photo, 'photo', 'the photo stays for "Retry this photo"');
    f.finish(); checks++;
  }

  // 5. The connection is cut after the suggestion: the same photo is asked for again and the stored run comes back.
  {
    const wire = streamed();
    let asked = 0;
    const f = fixture({fetcher: async () => wire.response, request: async url => {
      if (url !== RESOLVE) return {};
      asked += 1;
      if (asked < 3) throw httpError(409, 'An identical recognition run is already in progress');
      return result('Nami', 'OP01-016');
    }});
    await settle();
    const pending = f.scanner.recognise('photo'); await settle();
    wire.send(suggestion()); await settle();
    wire.cut(); await until(() => asked === 3, 'the scanner asked again until the run was stored'); await pending; await settle();
    const item = f.scanner.items[0];
    assert.equal(asked, 3, 'waited while the scan was still being stored, then got it');
    assert.deepEqual(f.resolves().map(call => Object.keys(call.body)), [['image_data_url'], ['image_data_url'], ['image_data_url']],
      'the same photo, never force_refresh: no second paid reading');
    assert.equal(item.failed, false); assert.equal(item.run.id, 'run-1'); assert.equal(item.quickOutcome, 'confirmed');
    f.finish(); checks++;
  }

  // 6. The stream ends without a final line (a proxy closed it): the same recovery.
  {
    const wire = streamed();
    const f = fixture({fetcher: async () => wire.response, request: async url => url === RESOLVE ? result('Nami', 'OP01-016') : {}});
    await settle();
    const pending = f.scanner.recognise('photo'); await settle();
    wire.send({event: 'reading'}); wire.end(); await pending; await settle();
    assert.equal(f.resolves().length, 1); assert.equal(f.scanner.items[0].run.id, 'run-1');
    f.finish(); checks++;
  }

  // 7. Not deployed or switched off (404): the older request is used, and the stream is not asked again.
  {
    const f = fixture({fetcher: async () => ({ok: false, status: 404}), request: async url => url === RESOLVE ? result('Nami', 'OP01-016') : {}});
    await settle();
    await f.scanner.recognise('photo'); await settle();
    assert.equal(f.streams().length, 1); assert.equal(f.resolves().length, 1);
    assert.equal(f.scanner.items[0].run.id, 'run-1');
    assert.equal(f.w.DropRateScanStream.available(), false);
    await f.scanner.recognise('photo-2'); await settle();
    assert.equal(f.streams().length, 1, 'not asked a second time'); assert.equal(f.resolves().length, 2);
    f.finish(); checks++;
  }

  // 8. Could not connect, or any other refusal before a line: the older request reports it in the usual words.
  {
    const f = fixture({fetcher: async () => { throw new TypeError('Failed to fetch'); },
      request: async url => url === RESOLVE ? result('Nami', 'OP01-016') : {}});
    await settle();
    await f.scanner.recognise('photo'); await settle();
    assert.equal(f.resolves().length, 1); assert.equal(f.scanner.items[0].run.id, 'run-1');
    f.finish();
    const g = fixture({fetcher: async () => ({ok: false, status: 422}),
      request: async url => { if (url === RESOLVE) throw httpError(422, 'That file is not a photo we can read.'); return {}; }});
    await settle();
    await g.scanner.recognise('photo'); await settle();
    assert.equal(g.scanner.items[0].error, 'That file is not a photo we can read.'); assert.equal(g.scanner.items[0].failed, true);
    assert.equal(g.w.DropRateScanStream.available(), true, 'only "not found" switches the stream off');
    g.finish(); checks++;
  }

  // 9. Too many scans at once (429): nothing was read; the scanner waits and sends the photo to the stream again.
  {
    const wire = streamed();
    let attempt = 0;
    const f = fixture({fetcher: async () => (attempt++ === 0 ? streamed(429).response : wire.response)});
    await settle();
    const pending = f.scanner.recognise('photo'); await until(() => f.streams().length === 2, 'sent again after the wait');
    assert.equal(f.streams().length, 2); assert.equal(f.resolves().length, 0);
    wire.send(final(result('Nami', 'OP01-016'))); wire.end(); await pending; await settle();
    assert.equal(f.scanner.items[0].run.id, 'run-1'); assert.equal(f.scanner.items[0].failed, false);
    f.finish(); checks++;
  }

  // 10. The recognition service's quota is used up: the seller is told scanning is paused, the item and its
  //     photo stay, nothing is re-read automatically, and "Retry this photo" reads it again.
  {
    const wire = streamed(), retry = streamed();
    let attempt = 0;
    const f = fixture({fetcher: async () => (attempt++ === 0 ? wire.response : retry.response)});
    await settle();
    const s = f.scanner;
    const pending = s.recognise('photo'); await settle();
    wire.send(final(failedRun('VISION_QUOTA_EXHAUSTED'))); wire.end(); await pending; await settle();
    const item = s.items[0];
    assert.equal(item.error, PAUSED);
    assert.doesNotMatch(item.error, /could not complete/i);
    assert.equal(f.streams().length, 1, 'no automatic second reading while the quota is exhausted');
    assert.equal(s.items.length, 1, 'the queued item is kept'); assert.equal(item.photo, 'photo', 'and so is its photo');
    assert.equal(item.selected, null); assert.equal(item.candidates.length, 0);
    s.openDetails(item);
    assert.match(s.details.textContent, /Scanning is paused: our recognition service has reached its limit/);
    assert.match(s.details.textContent, /Retry this photo/);
    s.closeDetails();
    const again = s.recognise(item.photo, item, {force: true}); await settle();
    assert.deepEqual(f.streams()[1].body, {image_data_url: 'photo', force_refresh: true});
    retry.send(final(result('Nami', 'OP01-016'))); retry.end(); await again; await settle();
    assert.equal(s.items.length, 1); assert.equal(item.error, null); assert.equal(item.run.id, 'run-1');
    f.finish(); checks++;
  }

  // 11. The same wording without the stream (older request), and the busy wording for a true rate limit.
  {
    const f = fixture({settings: {resolve_stream: false}, fetcher: async () => { throw new Error('the stream must not be used'); },
      request: async url => url === RESOLVE ? failedRun('VISION_QUOTA_EXHAUSTED') : {}});
    await settle();
    await f.scanner.recognise('photo'); await settle();
    assert.equal(f.streams().length, 0); assert.equal(f.resolves().length, 1, 'no automatic re-read');
    assert.equal(f.scanner.items[0].error, PAUSED);
    f.finish();
    const g = fixture({settings: {resolve_stream: false}, fetcher: async () => ({ok: false, status: 500}),
      request: async url => url === RESOLVE ? failedRun('VISION_RATE_LIMITED') : {}});
    await settle();
    await g.scanner.recognise('photo'); await settle();
    assert.equal(g.scanner.items[0].error, 'Scanning is busy right now. Your photo is saved; try again in a moment.');
    assert.equal(g.resolves().length, 2, 'a busy moment is read again once, as any failed run is');
    assert.deepEqual(g.resolves()[1].body, {image_data_url: 'photo', force_refresh: true});
    g.finish();
    const other = fixture({settings: {resolve_stream: false}, fetcher: async () => ({ok: false, status: 500}),
      request: async url => url === RESOLVE ? failedRun('VISION_PROVIDER_ERROR') : {}});
    await settle();
    await other.scanner.recognise('photo'); await settle();
    assert.equal(other.scanner.items[0].error, 'Recognition could not complete. Retry this photo before choosing a match.');
    other.finish(); checks++;
  }

  // 12. Without scanner-stream.js the scanner works exactly as before, whatever the setting says.
  {
    const f = fixture({withStream: false, fetcher: async () => { throw new Error('no stream client'); },
      request: async url => url === RESOLVE ? result('Nami', 'OP01-016') : {}});
    await settle();
    await f.scanner.recognise('photo'); await settle();
    assert.equal(f.streams().length, 0); assert.equal(f.resolves().length, 1); assert.equal(f.scanner.items[0].run.id, 'run-1');
    f.finish(); checks++;
  }

  // 13. What may be shown as a suggestion, and whose picture.
  {
    const f = fixture({fetcher: async () => ({ok: false, status: 404})});
    const S = f.w.DropRateScanStream, quick = suggestion().quick_match;
    assert.equal(S.provisional({...quick, confirmed: true}, null), null, 'never something marked confirmed');
    assert.equal(S.provisional({...quick, state: 'FINAL'}, null), null);
    assert.equal(S.provisional({...quick, candidate_snapshot: {}}, null), null);
    assert.equal(S.provisional(null, null), null);
    assert.equal(S.provisional({...quick, image_url: 'javascript:alert(1)'}, null).image_url, null, 'only https pictures');
    const instantGuess = {state: 'QUICK_MATCH_CHECKING', confirmed: false, image_url: 'https://images.example/instant.png',
      reference: {provider: 'CardTrader', provider_id: 'ref-1'}, candidate_snapshot: {name: 'Nami', card_number: 'OP01-016', game: 'One Piece'}};
    assert.equal(S.provisional({...quick, image_url: null}, instantGuess).image_url, 'https://images.example/instant.png',
      'the same card keeps the instant guess\'s picture');
    assert.equal(S.provisional(quick, instantGuess).image_url, 'https://images.example/nami.png', 'its own picture wins');
    const otherCard = {...instantGuess, reference: {provider: 'CardTrader', provider_id: 'ref-7'},
      candidate_snapshot: {name: 'Zoro', card_number: 'OP01-025', game: 'One Piece'}};
    assert.equal(S.provisional({...quick, image_url: null}, otherCard).image_url, null, 'never another card\'s picture');
    assert.equal(S.failure({error_code: 'VISION_QUOTA_EXHAUSTED'}), PAUSED); assert.equal(S.PAUSED_MESSAGE, PAUSED);
    assert.equal(S.failure({error_code: 'VISION_PROVIDER_ERROR'}), null); assert.equal(S.failure(null), null);
    assert.equal(S.paused({error_code: 'VISION_QUOTA_EXHAUSTED'}), true); assert.equal(S.paused({error_code: 'VISION_RATE_LIMITED'}), false);
    f.finish(); checks++;
  }

  // 14. With an instant guess already on the strip, the suggestion takes over without a flicker of state.
  {
    const wire = streamed();
    const f = fixture({settings: {quick_match: true}, fetcher: async () => wire.response,
      request: async url => url === QUICK ? {quick_match: {source: 'STORED_PICTURE_INDEX', catalogue_id: null, state: 'QUICK_MATCH_CHECKING',
        confirmed: false, image_url: 'https://images.example/instant.png', reference: {provider: 'CardTrader', provider_id: 'ref-1'},
        candidate_snapshot: {game: 'One Piece', name: 'Nami', card_number: 'OP01-016'}}, final: false} : {}});
    await settle();
    const pending = f.scanner.recognise('photo'); await settle();
    assert.match(f.strip(), /Looks like Nami · OP01-016 · checking…/);
    assert.equal(f.tile().querySelector('img').src, 'https://images.example/instant.png');
    wire.send(suggestion('Nami', 'OP01-016', {image_url: null})); await settle();
    assert.match(f.strip(), /Looks like Nami · OP01-016 · checking…/);
    assert.equal(f.tile().querySelector('img').src, 'https://images.example/instant.png', 'the picture is kept for the same card');
    assert.equal(f.scanner.items[0].quick.source, 'READING');
    wire.send(final(result('Nami', 'OP01-016'))); wire.end(); await pending; await settle();
    assert.equal(f.scanner.items[0].quickOutcome, 'confirmed');
    f.finish(); checks++;
  }

  console.log('Scanner stream: ' + checks + ' progressive-result and limit-wording scenarios passed.');
})().catch(error => { console.error(error); process.exit(1); });
