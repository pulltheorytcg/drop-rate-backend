/* The early sheet (8 Dec 2026, Fable's conditions 2-4): the free reader's card streams in before the paid answer.
   The real scanner script runs in jsdom; the scan request is a fake event stream the test releases step by step.
   Every failure mode ends in a result or a retry, never a row stuck on "Checking…"; the paid answer never moves
   what was shown; nothing is added from the free answer alone; no version is preselected. */
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const {TextDecoder, TextEncoder} = require('node:util');
const base = path.join(__dirname, '../../backend/app/static');
const source = fs.readFileSync(path.join(base, 'scanner-flow.js'), 'utf8');
const priceSource = fs.readFileSync(path.join(base, 'reference-value-display.js'), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));
async function settle() { for (let i = 0; i < 20; i++) await tick(); await new Promise(resolve => setTimeout(resolve, 40)); }
let checks = 0;

const card = (n, number, name, extra = {}) => ({id: `candidate-${n}`, catalogue_id: `card-${n}`, rank: n, score: 0.9 - n * 0.01,
  source_kind: 'CATALOGUE', provider_id: `prov-${n}`, candidate_snapshot: {name, game: 'One Piece', set_name: 'Set ' + n,
    card_number: number, language: 'English', product_type: 'CARD'}, ...extra});
const answer = candidates => ({run: {id: 'run-1', decision: 'EXACT_CANDIDATE', top_catalogue_id: candidates[0]?.catalogue_id,
  ai_observation: {object_type: 'CARD', game: 'One Piece', language: 'English'}}, candidates});
const free = (name, number, printings = [{provider_id: 'prov-1', set_id: 'OP13', rarity: 'SR', language: 'English'}]) =>
  ({card: {name, number}, printings, by: 'NAME'});
const sse = (name, data) => `event: ${name}\ndata: ${JSON.stringify(data)}\n\n`;

/* A response whose body yields the given chunks, each after its gate (a promise) resolves. */
function streamResponse(parts) {
  const encoder = new TextEncoder();
  let index = 0;
  return {ok: true, status: 200, headers: {get: () => 'text/event-stream'},
    body: {getReader: () => ({
      async read() {
        if (index >= parts.length) return {done: true};
        const part = parts[index++];
        if (part.gate) await part.gate;
        return {done: false, value: encoder.encode(part.text)};
      },
      cancel() {}})}};
}
function deferred() { let resolve; const promise = new Promise(r => { resolve = r; }); return {promise, resolve}; }

function fixture(resolveHandler, {early = true, streams = true} = {}) {
  const dom = new JSDOM('<button id="launch">Scan</button>', {url: 'https://example.test', runScripts: 'outside-only', pretendToBeVisual: true});
  const w = dom.window;
  w.TextDecoder = TextDecoder; w.TextEncoder = TextEncoder;
  w.HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  w.HTMLDialogElement.prototype.close = function () { this.open = false; };
  w.HTMLMediaElement.prototype.play = async () => {};
  w.URL.createObjectURL = () => 'blob:preview'; w.URL.revokeObjectURL = () => {};
  const fetched = [];
  w.fetch = async url => { fetched.push(String(url)); return {ok: false}; };
  w.eval(priceSource); w.eval(source);
  const calls = [];
  let resolves = 0;
  const scanner = new w.DropRateScanner.Scanner({role: 'seller', streams,
    session: () => ({access_token: 'test-token', user: {id: 'account-a'}}),
    scanSettings: async () => ({scan_settings: {free_first_early: early, max_concurrent_scans: 2}}),
    request: async (url, options = {}) => {
      calls.push({url, options, body: options.body ? JSON.parse(options.body) : null});
      if (url === '/api/v1/recognition/resolve') return resolveHandler(options, resolves++);
      if (url.startsWith('/api/v1/recognition/early-versions?')) return {items: VERSIONS};
      return {};
    },
    afterSave: async () => {}, viewInventory: () => {}});
  const quickAdds = [];
  scanner.quickAdd = async (item, candidate, opts = {}) => { quickAdds.push({candidate: candidate?.id, opts}); };
  return {w, scanner, calls, quickAdds, fetched, finish: () => { scanner.destroy(); w.close(); }};
}
const text = f => f.scanner.find('.dr-scan-strip').textContent;
// Every version of OP10-046 the server holds (catalogue and library), with printing labels.
const VERSIONS = [
  {key: 'catalogue:cat-1', source_kind: 'CATALOGUE', catalogue_id: 'cat-1', name: 'Kyros', card_number: 'OP10-046', set_name: 'Royal Blood',
   language: 'English', printing_label: 'Base'},
  {key: 'reference:Punk Records:OP10-046_p2', source_kind: 'REFERENCE', requires_materialization: true, provider: 'Punk Records',
   system_code: 'ONE_PIECE_CARD_GAME', language: 'English', provider_id: 'OP10-046_p2', name: 'Kyros', card_number: 'OP10-046',
   set_name: '569201', printing_label: 'Parallel (alternate art)',
   image_url: 'https://en.onepiece-cardgame.com/images/cardlist/card/OP10-046_p2.png'}];

(async () => {
  // The stream reader: events split across chunks, only the first "free", nothing after "result".
  {
    const f = fixture(async () => ({}));
    const seen = [];
    const response = streamResponse([{text: ':' + ' '.repeat(10) + '\n\nevent: fr'}, {text: 'ee\ndata: {"card":{"name":"A","number":"1"}}\n\n'},
      {text: sse('free', {card: {name: 'B', number: '2'}}) + sse('result', {ok: 1}) + sse('free', {card: {name: 'C', number: '3'}})}]);
    const result = await f.w.DropRateScanner.readEventStream(response, event => seen.push(event.data.card.name));
    assert.equal(result.ok, 1); assert.equal(seen.join(), 'A');
    await assert.rejects(f.w.DropRateScanner.readEventStream(streamResponse([{text: sse('free', {card: {name: 'A', number: '1'}})}])),
      error => error.code === 'STREAM_CUT' && error.status === 0);
    await assert.rejects(f.w.DropRateScanner.readEventStream(streamResponse([{text: sse('error', {status: 429, detail: 'busy'})}])),
      error => error.status === 429 && error.message === 'busy');
    f.finish(); checks++;
  }

  // Agree: the early card shows at once with "Checking…"; the paid answer agrees, the marker goes, the row does not
  // move; the phone's own clock gives the first-card time.
  {
    const gate = deferred();
    const f = fixture(async options => options.readStream(streamResponse([{text: sse('free', free('Silvers Rayleigh', 'OP13-066'))},
      {gate: gate.promise, text: sse('result', answer([card(1, 'OP13-066', 'Silvers Rayleigh'), card(2, 'OP13-066', 'Silvers Rayleigh (Parallel)')]))}]),
      options.onEvent));
    await settle();
    const running = f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    const resolve = f.calls.find(c => c.url === '/api/v1/recognition/resolve');
    assert.equal(resolve.options.headers.Accept, 'text/event-stream');
    const item = f.scanner.items[0];
    assert.equal(item.status, 'processing'); assert.equal(item.early.card.name, 'Silvers Rayleigh');
    assert.match(text(f), /Silvers Rayleigh · OP13-066/); assert.match(text(f), /Checking…/);
    gate.resolve(); await running; await settle();
    assert.equal(item.early.outcome, 'agreed'); assert.equal(item.candidates[0].id, 'candidate-1');
    assert.doesNotMatch(text(f), /Checking…/);
    assert.equal(f.quickAdds.length, 0, 'nothing added without a tap');
    const timing = f.calls.find(c => c.url.endsWith('/client-timing'));
    assert.ok(timing, 'client timing sent');
    assert.equal(timing.body.early.first_card_by, 'free'); assert.equal(timing.body.early.shown_early, true);
    assert.ok(timing.body.early.first_card_ms >= 0 && timing.body.early.agreed === true);
    f.finish(); checks++;
  }

  // Agree after a tap made before the paid answer: the waiting add is sent, for the version tapped.
  {
    const gate = deferred();
    const f = fixture(async options => options.readStream(streamResponse([
      {text: sse('free', free('Kyros', 'OP10-046', [{provider_id: 'prov-1', set_id: 'OP10'}, {provider_id: 'prov-2', set_id: 'PRB02'}]))},
      {gate: gate.promise, text: sse('result', answer([card(1, 'OP10-046', 'Kyros'), card(2, 'OP10-046', 'Kyros')]))}]), options.onEvent));
    await settle();
    const running = f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    f.scanner.showReview(); await settle();
    const tiles = [...f.scanner.find('.dr-scan-review-list').querySelectorAll('[data-early-choice]')];
    assert.equal(tiles.length, 2, 'every printing is a tile');
    assert.ok(tiles.every(t => !t.classList.contains('selected') && t.getAttribute('aria-pressed') !== 'true'), 'nothing preselected');
    tiles.find(t => t.dataset.earlyChoice === 'prov-2').click(); await settle();
    assert.equal(f.scanner.view, 'camera', 'the camera is back for the next card');
    assert.match(text(f), /Adding when checked…/);
    gate.resolve(); await running; await settle();
    assert.equal(f.quickAdds.length, 1); assert.equal(f.quickAdds[0].candidate, 'candidate-2'); assert.equal(f.quickAdds[0].opts.queued, true);
    const taps = f.calls.filter(c => c.url.endsWith('/early-tap')).map(c => c.body);
    assert.equal(taps.length, 1); assert.equal(taps[0].shown_by, 'free'); assert.equal(taps[0].action, 'version'); assert.equal(taps[0].before_paid, true);
    f.finish(); checks++;
  }

  // Fable, 8 Dec: an early Add during the wait shows "Adding when checked…" on the row, the camera comes straight
  // back, and a SECOND scan starts and finishes while the first row is still pending; the first add goes after.
  {
    const gate = deferred();
    const f = fixture(async (options, n) => n === 0
      ? options.readStream(streamResponse([{text: sse('free', free('Nami', 'OP01-016'))},
        {gate: gate.promise, text: sse('result', answer([card(1, 'OP01-016', 'Nami')]))}]), options.onEvent)
      : options.readStream(streamResponse([{text: sse('result', answer([card(3, 'OP02-001', 'Zoro')]))}]), options.onEvent));
    await settle();
    const first = f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    f.scanner.showReview(); await settle();
    f.scanner.find('.dr-scan-review-list').querySelector('[data-early-add]').click(); await settle();
    const [one] = f.scanner.items;
    assert.equal(one.status, 'processing'); assert.ok(one.early.queued, 'the add is waiting for the check');
    assert.equal(f.scanner.view, 'camera', 'no waiting screen: the camera is back');
    assert.match(text(f), /Adding when checked…/);
    assert.equal(f.quickAdds.length, 0, 'nothing added from the free answer alone');
    await f.scanner.recognise('data:image/jpeg;base64,BB=='); await settle();
    assert.equal(f.calls.filter(c => c.url === '/api/v1/recognition/resolve').length, 2, 'the second scan was sent');
    const two = f.scanner.items.find(item => item !== one);
    assert.notEqual(two.status, 'processing', 'the second scan finished'); assert.equal(two.candidates[0].id, 'candidate-3');
    assert.equal(one.status, 'processing'); assert.match(text(f), /Adding when checked…/);
    gate.resolve(); await first; await settle();
    assert.equal(f.quickAdds.length, 1); assert.equal(f.quickAdds[0].candidate, 'candidate-1'); assert.equal(f.quickAdds[0].opts.queued, true);
    assert.doesNotMatch(text(f), /Adding when checked…/);
    f.finish(); checks++;
  }

  // "Mine isn't here" (Fable, 8 Dec): his printing is not among the tiles. Tapped before the paid answer, it queues no
  // add; when the answer is in, every version of the number opens with its printing label; he picks his own,
  // which is chosen (not added: adding still waits for Add). With more than one printing there is no single Add.
  {
    const gate = deferred();
    const f = fixture(async options => options.readStream(streamResponse([
      {text: sse('free', free('Kyros', 'OP10-046', [{provider_id: 'prov-1', set_id: 'OP10'}, {provider_id: 'prov-2', set_id: 'OP10'}]))},
      {gate: gate.promise, text: sse('result', answer([card(1, 'OP10-046', 'Kyros'), card(2, 'OP10-046', 'Kyros')]))}]), options.onEvent));
    await settle();
    const running = f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    f.scanner.showReview(); await settle();
    const list = f.scanner.find('.dr-scan-review-list');
    assert.equal(list.querySelectorAll('[data-early-add]').length, 0, 'no single default Add with two printings');
    const notHere = list.querySelector('[data-early-not-here]');
    assert.ok(notHere, "the tiles end with Mine isn't here");
    notHere.click(); await settle();
    const item = f.scanner.items[0];
    assert.equal(item.early.notHere, true); assert.equal(item.early.queued, null);
    assert.match(f.scanner.find('.dr-scan-review-list').textContent, /Every version of No\. OP10-046 opens when the check finishes/);
    gate.resolve(); await running; await settle();
    assert.equal(f.quickAdds.length, 0, 'nothing added');
    const asked = f.calls.find(c => c.url.startsWith('/api/v1/recognition/early-versions?'));
    assert.ok(asked && asked.url.includes('number=OP10-046'), 'every version of the number was asked for');
    const sheet = f.scanner.details;
    assert.match(sheet.textContent, /All versions of No\. OP10-046/);
    const rows = [...sheet.querySelectorAll('[data-version]')];
    assert.equal(rows.length, 2);
    assert.match(sheet.textContent, /Parallel \(alternate art\)/); assert.match(sheet.textContent, /Base/);
    rows.find(r => r.dataset.version.includes('OP10-046_p2')).click(); await settle();
    assert.equal(f.scanner.edit.selected.reference_selection.provider_id, 'OP10-046_p2', 'his printing is chosen');
    assert.equal(f.quickAdds.length, 0, 'chosen, not added');
    const taps = f.calls.filter(c => c.url.endsWith('/early-tap')).map(c => c.body);
    assert.ok(taps.some(t => t.action === 'not_here' && t.before_paid === true), 'the tap is kept');
    f.finish(); checks++;
  }
  // One printing: one Add and "Mine isn't here" beside it.
  {
    const gate = deferred();
    const f = fixture(async options => options.readStream(streamResponse([{text: sse('free', free('Nami', 'OP01-016'))},
      {gate: gate.promise, text: sse('result', answer([card(1, 'OP01-016', 'Nami')]))}]), options.onEvent));
    await settle();
    const running = f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    f.scanner.showReview(); await settle();
    const list = f.scanner.find('.dr-scan-review-list');
    assert.equal(list.querySelectorAll('[data-early-add]').length, 1); assert.ok(list.querySelector('[data-early-not-here]'));
    gate.resolve(); await running; await settle();
    f.finish(); checks++;
  }

  // Live check 8 Dec: tile pictures come through our own image proxy (the publisher's site refuses cross-site loads, so
  // the raw URL drew blank tiles) and the label reads the printing label, set name and rarity, never "569201".
  {
    const gate = deferred();
    const tiles = [
      {provider_id: 'EB01-003', set_id: '569201', set_name: 'EXTRA BOOSTER -MEMORIAL COLLECTION- [EB-01]', rarity: 'Rare',
       printing_label: 'Base', image_url: 'https://en.onepiece-cardgame.com/images/cardlist/card/EB01-003.png',
       reference_image_path: '/api/v1/catalogue-browser/reference-image?provider=Punk+Records&provider_id=EB01-003&v=1'},
      {provider_id: 'EB01-003_p5', set_id: '569114', set_name: null, rarity: 'Special', printing_label: 'Parallel',
       image_url: 'https://en.onepiece-cardgame.com/images/cardlist/card/EB01-003_p5.png', reference_image_path: null}];
    const f = fixture(async options => options.readStream(streamResponse([{text: sse('free', free('Kid & Killer', 'EB01-003', tiles))},
      {gate: gate.promise, text: sse('result', answer([card(1, 'EB01-003', 'Kid & Killer')]))}]), options.onEvent));
    const fetched = [];
    f.w.fetch = async (url, options = {}) => {
      fetched.push(String(url));
      return {ok: true, status: 200, blob: async () => new f.w.Blob(['x'], {type: 'image/png'})};
    };
    await settle();
    const running = f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    f.scanner.showReview(); await settle(); await settle();
    const choices = [...f.scanner.find('.dr-scan-review-list').querySelectorAll('[data-early-choice]')];
    assert.equal(choices.length, 2);
    assert.equal(choices[0].textContent, 'Base · EB-01 · Rare', 'the set is named once, by its bracketed code');
    assert.equal(choices[1].textContent, 'Parallel · Special', 'an internal set number is never shown');
    assert.ok(!/569201|569114/.test(f.scanner.find('.dr-scan-review-list').textContent));
    assert.deepEqual(fetched.filter(u => u.includes('reference-image')), [tiles[0].reference_image_path], 'the picture comes through our proxy');
    assert.ok(!fetched.some(u => u.includes('onepiece-cardgame.com')), 'never the publisher URL');
    const img = choices[0].querySelector('img');
    assert.equal(img.hidden, false); assert.equal(img.getAttribute('src'), 'blob:preview');
    assert.equal(choices[1].querySelector('img').hidden, true, 'no proxy path: no broken picture');
    gate.resolve(); await running; await settle();
    f.finish(); checks++;
  }

  // Mobile live check, 8 Dec: a tile repeated its set name (nine lines on a phone) and three promo tiles read alike.
  {
    const f = fixture(async () => ({}));
    const label = f.w.DropRateScanner.earlyTileLabel;
    const row = [
      {provider_id: 'EB01-003_p1', printing_label: 'Alt art – BOOSTER PACK -THE AZURE SEA’S SEVEN- [OP14-EB04]',
       set_name: 'BOOSTER PACK -THE AZURE SEA’S SEVEN- [OP14-EB04]', rarity: 'Special'},
      {provider_id: 'EB01-003', printing_label: 'Base', set_name: 'EXTRA BOOSTER -MEMORIAL COLLECTION- [EB-01]', rarity: 'Rare'},
      ...[2, 3, 4].map(n => ({provider_id: `EB01-003_p${n}`, printing_label: 'Same art, different release', set_name: 'Promotion card', rarity: 'Rare'})),
      {provider_id: 'P-1', printing_label: 'Promo', set_name: 'Promotion card', rarity: 'Rare'},
      {provider_id: 'P-2', printing_label: 'Promo', set_name: 'Promotion card', rarity: 'Rare'}];
    assert.deepEqual(row.map(p => label(p, row)), ['Alt art · OP14-EB04 · Special', 'Base · EB-01 · Rare',
      'Same art, different release · Promotion card · Rare · Version 2', 'Same art, different release · Promotion card · Rare · Version 3',
      'Same art, different release · Promotion card · Rare · Version 4', 'Promo · Promotion card · Rare · Version 1',
      'Promo · Promotion card · Rare · Version 2']);
    assert.equal(label({printing_label: 'Parallel', set_name: '569201', rarity: 'Special'}), 'Parallel · Special', 'no internal number');
    assert.equal(label({}), 'This version');
    f.finish(); checks++;
  }

  // Lead's rule, 8 Dec: on the early tiles, the "Mine isn't here" list and the version sheet, no picture is a raw
  // external URL (only our proxy, our stored copy or the scan photo) and no label is a bare internal number.
  {
    const gate = deferred();
    const external = 'https://en.onepiece-cardgame.com/images/cardlist/card/';
    const tiles = [
      {provider_id: 'EB01-003', set_id: '569201', set_name: '569201', rarity: 'Rare', image_url: external + 'EB01-003.png'},
      {provider_id: 'EB01-003_p2', set_id: '569901', set_name: null, rarity: null, image_url: external + 'EB01-003_p2.png'}];
    const tied = (n, extra = {}) => card(n, 'EB01-003', 'Kid & Killer', {image_url: external + `EB01-003_${n}.png`,
      candidate_snapshot: {name: 'Kid & Killer', game: 'One Piece', set_name: '569201', card_number: 'EB01-003', language: 'English',
        product_type: 'CARD', image_url: external + `EB01-003_${n}.png`, rarity: '1234'}, ...extra});
    const f = fixture(async options => options.readStream(streamResponse([{text: sse('free', free('Kid & Killer', 'EB01-003', tiles))},
      {gate: gate.promise, text: sse('result', {run: {id: 'run-1', decision: 'NEEDS_REVIEW', risk_flags: ['TIED_PRINTINGS'],
        ai_observation: {object_type: 'CARD', game: 'One Piece', language: 'English'}}, candidates: [tied(1), tied(2)]})}]), options.onEvent));
    // The version areas: the early tiles, the version sheet's choices and the "Mine isn't here" list.
    // ... and (lead, 8 Dec) the row's main picture, the strip's thumbnails and the details sheet: proxy first everywhere.
    const shown = () => [...f.w.document.querySelectorAll('[data-early-choice] img, .dr-scan-version-choice img, .dr-scan-versions img, '
      + '.dr-scan-review-thumb img, .dr-scan-tile img, .dr-scan-thumb img, .dr-scan-details img')]
      .map(img => img.getAttribute('src') || '').filter(Boolean);
    let seenVersionPictures = 0;
    const check = () => { for (const src of shown()) { seenVersionPictures++; assert.ok(!/^https?:\/\//.test(src), `no raw external picture: ${src}`); } };
    const labels = () => [...f.w.document.querySelectorAll('.dr-scan-version-label')].map(el => el.textContent.trim());
    await settle();
    const running = f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    f.scanner.showReview(); await settle();
    const early = labels();
    assert.ok(early.length >= 2, 'early tiles drawn'); check();
    f.scanner.find('.dr-scan-review-list').querySelector('[data-early-not-here]').click(); await settle();
    gate.resolve(); await running; await settle(); await settle();
    const versionsList = labels(); check();
    f.scanner.renderDetails?.(); await settle();
    f.scanner.closeDetails?.(); f.scanner.showReview(); await settle();
    f.scanner.render(); await settle(); check();
    const all = [...early, ...versionsList, ...labels()];
    for (const label of all) assert.doesNotMatch(label, /^\s*\d+\s*$/, `no bare number as a label: "${label}"`);
    assert.ok(!all.some(label => /569201|569901|1234/.test(label)), `no internal id in any label: ${all.join(' | ')}`);
    check();
    f.finish(); checks++;
  }

  // Disagree after a tap: the early card stays first, the paid card is "Another possibility", nothing is added.
  {
    const gate = deferred();
    const f = fixture(async options => options.readStream(streamResponse([{text: sse('free', free('Kaido', 'P-040'))},
      {gate: gate.promise, text: sse('result', answer([card(1, 'ST04-003', 'Kaido'), card(2, 'P-040', 'Kaido')]))}]), options.onEvent));
    await settle();
    const running = f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    f.scanner.showReview(); await settle();
    f.scanner.find('[data-early-add]').click(); await settle();
    gate.resolve(); await running; await settle();
    const item = f.scanner.items[0];
    assert.equal(item.early.outcome, 'disagreed'); assert.equal(item.candidates[0].id, 'candidate-2', 'the early card stays first');
    assert.equal(item.early.another.id, 'candidate-1'); assert.equal(item.early.ask, true); assert.equal(item.selected, null);
    assert.equal(f.quickAdds.length, 0, 'a waiting add is never sent on a disagreement');
    assert.equal(f.scanner.view, 'camera'); assert.doesNotMatch(text(f), /Adding when checked…|Added/);
    f.scanner.showReview(); await settle();
    const list = f.scanner.find('.dr-scan-review-list').textContent;
    assert.match(list, /Another possibility/); assert.match(list, /Nothing was added/); assert.doesNotMatch(list, /Checking…/);
    f.finish(); checks++;
  }

  // The stream is cut after "free": the scan is sent once more and ends with the stored answer, not "Checking…".
  {
    const f = fixture(async (options, n) => n === 0
      ? options.readStream(streamResponse([{text: sse('free', free('Shanks', 'OP06-007'))}]), options.onEvent)
      : answer([card(1, 'OP06-007', 'Shanks')]));
    await settle();
    await f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    assert.equal(f.calls.filter(c => c.url === '/api/v1/recognition/resolve').length, 2, 'retried once');
    assert.notEqual(f.scanner.items[0].status, 'processing'); assert.doesNotMatch(text(f), /Checking…/);
    f.finish(); checks++;
  }

  // Cut twice: the second cut is a failure with "Retry this photo", never a stuck row.
  {
    const f = fixture(async options => options.readStream(streamResponse([{text: sse('free', free('Shanks', 'OP06-007'))}]), options.onEvent));
    await settle();
    await f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    assert.equal(f.calls.filter(c => c.url === '/api/v1/recognition/resolve').length, 2);
    assert.equal(f.scanner.items[0].status, 'unresolved'); assert.equal(f.scanner.items[0].failed, true);
    assert.doesNotMatch(text(f), /Checking…/);
    f.finish(); checks++;
  }

  // "free" after "result", and a second "free": both ignored.
  {
    const f = fixture(async options => options.readStream(streamResponse([
      {text: sse('result', answer([card(1, 'OP01-001', 'Zoro')])) + sse('free', free('Nami', 'OP01-016'))}]), options.onEvent));
    await settle(); await f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    assert.equal(f.scanner.items[0].early, null);
    const g = fixture(async options => options.readStream(streamResponse([
      {text: sse('free', free('Nami', 'OP01-016')) + sse('free', free('Zoro', 'OP01-001'))},
      {text: sse('result', answer([card(1, 'OP01-016', 'Nami')]))}]), options.onEvent));
    await settle(); await g.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    assert.equal(g.scanner.items[0].early.card.name, 'Nami');
    f.finish(); g.finish(); checks++;
  }

  // No streaming support (no body reader): the events are read at the end; the answer is today's.
  {
    const f = fixture(async options => options.readStream({ok: true, headers: {get: () => 'text/event-stream'},
      text: async () => sse('free', free('Nami', 'OP01-016')) + sse('result', answer([card(1, 'OP01-016', 'Nami')]))}, options.onEvent));
    await settle(); await f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    assert.equal(f.scanner.items[0].candidates[0].id, 'candidate-1'); assert.notEqual(f.scanner.items[0].status, 'processing');
    f.finish(); checks++;
  }

  // A full reading queue arrives as an error event (429): the photo waits and is sent again, as today.
  {
    const f = fixture(async (options, n) => n === 0
      ? options.readStream(streamResponse([{text: sse('error', {status: 429, detail: 'Too many scans'})}]), options.onEvent)
      : answer([card(1, 'OP01-016', 'Nami')]));
    await settle(); await f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    assert.equal(f.calls.filter(c => c.url === '/api/v1/recognition/resolve').length, 2);
    assert.notEqual(f.scanner.items[0].status, 'processing');
    f.finish(); checks++;
  }

  // Streaming unavailable on the page after all (its request function cannot read a stream): the scanner stops asking
  // for one and sends the photo once more as a plain request; the answer shows as today, no early row.
  {
    const f = fixture(async (options, n) => {
      if (options.readStream) { const error = new Error('This page cannot read a streamed answer.'); error.code = 'STREAM_UNREADABLE'; throw error; }
      return answer([card(1, 'OP01-016', 'Nami')]);
    });
    await settle(); await f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    const sent = f.calls.filter(c => c.url === '/api/v1/recognition/resolve');
    assert.equal(sent.length, 2); assert.equal(sent[0].options.headers?.Accept, 'text/event-stream');
    assert.equal(sent[1].options.headers?.Accept, undefined, 'the second is a plain request');
    const item = f.scanner.items[0];
    assert.equal(item.candidates[0].id, 'candidate-1'); assert.notEqual(item.status, 'processing'); assert.equal(item.early, null);
    assert.equal(f.scanner.earlyOn, false, 'no stream asked for again on this page');
    f.finish(); checks++;
  }

  // Off for this account, or a host page that cannot read a stream: today's request exactly.
  for (const setup of [{early: false}, {streams: false}]) {
    const f = fixture(async () => answer([card(1, 'OP01-016', 'Nami')]), setup);
    await settle(); await f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    const resolve = f.calls.find(c => c.url === '/api/v1/recognition/resolve');
    assert.equal(resolve.options.headers?.Accept, undefined); assert.equal(resolve.options.readStream, undefined);
    const timing = f.calls.find(c => c.url.endsWith('/client-timing'));
    assert.ok(!timing || timing.body.early === undefined);
    f.finish(); checks++;
  }

  // Rendered first-card check, extended to the early row (Plan 25 section C rule, 8 Dec): Sunny's 10 free-first
  // scans of 8 Dec. The early row shows the free reader's card (name, number) at once with its printings as tiles,
  // nothing preselected; when the server's answer arrives the same card is first (name, number, set, picture).
  {
    const replay = JSON.parse(fs.readFileSync(path.join(__dirname, '../fixtures/free_first_replay_20261208.json'), 'utf8')).scans;
    assert.equal(replay.length, 10);
    for (const scanCase of replay) {
      const expected = scanCase.served.find(c => c.id === scanCase.expected_first);
      const snap = expected.candidate_snapshot;
      const number = snap.card_number || scanCase.record.snapped_number;
      const printings = scanCase.served.filter(c => (c.candidate_snapshot.card_number || '') === (snap.card_number || '') && c.provider_id)
        .map(c => ({provider_id: c.provider_id, set_id: c.candidate_snapshot.set_name, language: c.candidate_snapshot.language, image_url: c.image_url}));
      const gate = deferred();
      const f = fixture(async options => options.readStream(streamResponse([
        {text: sse('free', {card: {name: snap.name, number}, printings, by: scanCase.record.accepted_by})},
        {gate: gate.promise, text: sse('result', {run: {id: 'run-1', decision: 'EXACT_CANDIDATE', top_catalogue_id: scanCase.served[0].catalogue_id,
          ai_observation: {object_type: 'CARD', language: snap.language || 'English'}}, candidates: scanCase.served,
          free_reader: {accepted: true, shown_first: true, candidate_id: scanCase.expected_first}})}]), options.onEvent));
      await settle();
      const running = f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
      const item = f.scanner.items[0];
      assert.equal(item.status, 'processing', `${number}: still waiting for the paid answer`);
      assert.ok(text(f).includes(snap.name), `${number}: early name`);
      f.scanner.showReview(); await settle();
      const list = f.scanner.find('.dr-scan-review-list');
      assert.ok(list.textContent.includes(number), `${number}: early number`);
      const tiles = [...list.querySelectorAll('[data-early-choice]')];
      if (printings.length > 1) assert.equal(tiles.length, printings.length, `${number}: every printing a tile`);
      assert.ok(tiles.every(t => !t.classList.contains('selected') && t.getAttribute('aria-pressed') !== 'true'), `${number}: nothing preselected`);
      gate.resolve(); await running; await settle();
      assert.equal(item.early.outcome, 'agreed', `${number}: the paid answer agrees`);
      assert.equal(item.candidates[0].id, scanCase.expected_first, `${number}: same card first after the answer`);
      f.scanner.openDetails(item);
      const sheet = f.scanner.details;
      assert.ok(sheet.querySelector('.dr-scan-result-name').textContent.includes(snap.name), `${number}: name on the sheet`);
      const identity = sheet.querySelector('.dr-scan-result-identity')?.textContent || '';
      if (snap.card_number) assert.ok(identity.includes(snap.card_number), `${number}: number on the sheet`);
      if (snap.set_name) assert.ok(identity.includes(snap.set_name), `${number}: set on the sheet`);
      const pictures = [...sheet.querySelectorAll('.dr-scan-photo-pair img')].map(img => img.getAttribute('src') || '');
      // The first card's own picture through our image proxy (8 Dec: never the publisher's URL first).
      assert.ok(f.fetched.some(url => url.includes(`/candidates/${scanCase.expected_first}/image`)), `${number}: picture`);
      assert.ok(!pictures.some(src => /^https?:\/\//.test(src)), `${number}: no raw external picture`);
      f.finish();
    }
    checks++;
  }

  console.log(`Early sheet: ${checks} stream, agree, tap, scan-on-while-pending, replay-early-row, not-here, tile-pictures, tile-labels, own-pictures-and-labels, disagree, cut, late, duplicate, no-stream, busy and off scenarios passed.`);
})().catch(error => { console.error(error); process.exit(1); });
