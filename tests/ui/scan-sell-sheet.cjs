/* Plan 27, the CAMERA path (owner's live scan 11 Dec 2026, run 2a3ee555): a camera scan's result is answered in the
   details sheet, never in the review list, so "Sell for £X" must be offered there. The real scanner and the real
   scan-sell.js run in jsdom; only the network is a fake. The review list is never opened in these checks.
   - Off (no module, OFF): the sheet is exactly as before; not sellable: scan-sell.js's one line why, Add as before.
   - SELL: the block sits above the sheet's Add, which stays usable; Sell adds once and sells that copy.
   - The 10 s window holds the sheet's Add and its version tiles; Undo gives them back, nothing added.
   - A version tapped in the sheet is asked for once, as versionTapped; tapping back asks nothing again. */
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const base = path.join(__dirname, '../../backend/app/static');
const source = fs.readFileSync(path.join(base, 'scanner-flow.js'), 'utf8');
const priceSource = fs.readFileSync(path.join(base, 'reference-value-display.js'), 'utf8');
const sellSource = fs.readFileSync(path.join(base, 'scan-sell.js'), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));
async function settle() { for (let i = 0; i < 20; i++) await tick(); await new Promise(r => setTimeout(r, 5)); for (let i = 0; i < 20; i++) await tick(); }
let checks = 0;

const card = (n, extra = {}) => ({id: `candidate-${n}`, catalogue_id: `card-${n}`, rank: n, score: 0.95, source_kind: 'CATALOGUE',
  market_value_minor: 1250, market_value_source: 'CARDMARKET_ESTIMATE', pricing_updated_at: '2026-12-02T01:41:04Z',
  image_url: `https://example.test/card-${n}.png`,
  candidate_snapshot: {name: 'Kyros', game: 'One Piece', set_name: 'Royal Blood', card_number: 'OP10-046', language: 'English',
    variant: n === 1 ? 'Base' : 'Parallel', product_type: 'CARD'}, ...extra});
const scan = () => ({run: {id: 'run-1', decision: 'NEEDS_REVIEW', top_catalogue_id: 'card-1', risk_flags: [],
  ai_observation: {object_type: 'CARD', game: 'One Piece', language: 'English', name_guess: 'Kyros', card_number: 'OP10-046'}},
  candidates: [card(1), card(2)]});
const SELL = {offer: 'SELL', catalogue_id: 'card-1', price_minor: 1250, condition: 'Near Mint', missing: [], picture: 'OK',
  grace_seconds: 0};

function fixture({module = null, ready = async () => ({offer: 'OFF', reasons: ['FLAG_OFF'], missing: []}), result = scan, sellFails = []} = {}) {
  const dom = new JSDOM('<button id="launch">Scan</button>', {url: 'https://example.test', runScripts: 'outside-only', pretendToBeVisual: true});
  const w = dom.window;
  w.HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  w.HTMLDialogElement.prototype.close = function () { this.open = false; };
  w.HTMLMediaElement.prototype.play = async () => {};
  w.URL.createObjectURL = () => 'blob:preview'; w.URL.revokeObjectURL = () => {};
  w.fetch = async () => ({ok: false});
  w.eval(priceSource); w.eval(source);
  if (module === 'real') w.eval(sellSource);
  else if (module) w.DropRateScanSell = module(w);
  const calls = [], intakes = [], selects = [];
  let savedCatalogue = 'card-1';
  const scanner = new w.DropRateScanner.Scanner({role: 'seller',
    session: () => ({access_token: 'test-token', user: {id: 'account-a'}}),
    request: async (url, options = {}) => {
      calls.push({url, ...options});
      if (url.endsWith('/resolve')) return result();
      if (url.endsWith('/references/select')) { selects.push(JSON.parse(options.body)); return {catalogue_id: 'card-new', selected: {}}; }
      if (url.endsWith('/scan-sell/ready')) return ready(JSON.parse(options.body));
      if (url.endsWith('/owner/recognition-intake')) {
        intakes.push(JSON.parse(options.body || '{}'));
        { const sent = JSON.parse(options.body || '{}'); savedCatalogue = sent.selected_catalogue_id || sent.catalogue_id || savedCatalogue; }
        return {inventory: {id: 'inv-1', inventory_code: 'INV-1', version: 3}};
      }
      if (url.endsWith('/inv-1/sell')) { const fail = sellFails.shift(); if (fail) { const e = new Error(fail.message || 'Bad gateway'); if (fail.status) e.status = fail.status; throw e; } return {state: 'LIVE', item: {version: 4}}; }
      if (url.endsWith('/owner/inventory/inv-1') && options.method === 'GET') return {item: {catalogue_id: savedCatalogue, version: 3}, copies: []};
      return {};
    },
    afterSave: async () => {}, viewInventory: () => {}});
  const of = suffix => calls.filter(call => call.url.endsWith(suffix));
  const sheet = () => scanner.details;
  return {w, scanner, calls, of, sheet, intakes, selects, finish: () => { scanner.destroy(); w.close(); }};
}

// The camera path: the photo is read with the camera open, and the result tile opens the sheet.
async function cameraSheet(options) {
  const f = fixture(options);
  await f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
  assert.notEqual(f.scanner.view, 'review', 'the review list is not opened on the camera path');
  f.scanner.openDetails(f.scanner.items[0]); await settle();
  return f;
}

(async () => {
  // Off: identical sheet without the module, with OFF, ADD_ONLY, or a failed check.
  {
    const html = async options => { const f = await cameraSheet(options); const out = f.sheet().innerHTML; f.finish(); return out; };
    const today = await html({});
    assert.match(today, /data-details-save/);
    assert.equal(await html({module: 'real'}), today, 'flag off: the sheet is exactly as before');
    // Anything that cannot be sold gets scan-sell.js's one line saying why (the owner's ruling), never a Sell button,
    // and the sheet's Add is untouched.
    for (const ready of [async () => ({offer: 'ADD_ONLY', reasons: [], missing: []}), async () => { throw new Error('down'); }]) {
      const f = await cameraSheet({module: 'real', ready});
      assert.equal(f.sheet().querySelector('[data-scan-sell]'), null);
      assert.ok(f.sheet().querySelector('.dr-scan-sell-why'), 'one line saying why');
      assert.equal(f.sheet().querySelector('[data-details-save]').disabled, false);
      f.finish();
    }
    checks++;
  }
  // SELL on the camera path: the block above Add; Add usable; Sell adds once and sells that copy.
  {
    const asked = [];
    const f = await cameraSheet({module: 'real', ready: async body => { asked.push(body); return SELL; }});
    assert.deepEqual([asked[0].run_id, asked[0].catalogue_id, asked[0].version_tapped], ['run-1', 'card-1', false]);
    const sell = f.sheet().querySelector('[data-scan-sell]');
    const add = f.sheet().querySelector('[data-details-save]');
    assert.equal(sell.textContent, 'Sell for £12.50');
    assert.ok(sell.compareDocumentPosition(add) & f.w.Node.DOCUMENT_POSITION_FOLLOWING, 'the sell block is above Add');
    assert.equal(add.disabled, false, 'Add stays usable beside it');
    sell.click(); await settle(); await settle();
    assert.equal(f.of('/owner/recognition-intake').length, 1, 'one add');
    const sold = JSON.parse(f.of('/inventory/inv-1/sell')[0].body);
    assert.deepEqual([sold.version, sold.store_price_minor, sold.origin], [3, 1250, 'SCAN_SELL']);
    assert.match(f.sheet().textContent, /On sale at £12\.50/);
    assert.equal(f.sheet().querySelector('[data-details-save]').disabled, true, 'no second Add once it is on sale');
    assert.equal(f.of('/scan-sell/ready').length >= 1 && asked.every(b => b.catalogue_id === 'card-1'), true);
    f.finish(); checks++;
  }
  // The 10 s window holds the sheet's Add and version tiles; Undo gives them back; nothing added or sold.
  {
    const f = await cameraSheet({module: 'real', ready: async () => ({...SELL, grace_seconds: 1})});
    f.sheet().querySelector('[data-scan-sell]').click(); await settle();
    assert.equal(f.sheet().querySelector('[data-details-save]').disabled, true, 'Add held in the window');
    const tiles = [...f.sheet().querySelectorAll('.dr-scan-alternative')];
    assert.ok(tiles.length && tiles.every(t => t.disabled), 'version tiles held in the window');
    f.sheet().querySelector('[data-scan-sell-undo]').click(); await settle();
    assert.equal(f.sheet().querySelector('[data-details-save]').disabled, false, 'Undo gives Add back');
    await new Promise(r => setTimeout(r, 1100)); await settle();
    assert.equal(f.of('/owner/recognition-intake').length + f.calls.filter(c => c.url.endsWith('/sell')).length, 0);
    f.finish(); checks++;
  }
  // A version tapped in the sheet: asked once as versionTapped; tapping back asks nothing again.
  {
    const asked = [];
    const f = await cameraSheet({module: 'real', ready: async body => { asked.push(body); return {...SELL, catalogue_id: body.catalogue_id}; }});
    f.sheet().querySelector('[data-not-this-card]')?.click(); await settle();
    const other = [...f.sheet().querySelectorAll('.dr-scan-alternative')].find(t => /Parallel/.test(t.getAttribute('aria-label') || ''));
    assert.ok(other, 'the other version is offered as a tile');
    other.click(); await settle();
    const tapped = asked.filter(b => b.catalogue_id === 'card-2');
    assert.equal(tapped.length, 1); assert.equal(tapped[0].version_tapped, true);
    const back = [...f.sheet().querySelectorAll('.dr-scan-alternative')].find(t => /Base/.test(t.getAttribute('aria-label') || ''));
    back.click(); await settle();
    assert.equal(asked.filter(b => b.catalogue_id === 'card-1').length, 1, 'once per card');
    f.finish(); checks++;
  }
  // Right tapped first (the pick is saved; the scan is no longer a quick Add): Sell is still there, in the sheet and
  // on the list tile, and still adds once and sells (owner, 11 Dec: always there on a sellable raw card).
  for (const where of ['sheet', 'list']) {
    const f = await cameraSheet({module: 'real', ready: async () => SELL});
    f.sheet().querySelector('[data-score="right"]').click(); await settle();
    const item = f.scanner.items[0];
    assert.equal(item.status, 'matched', 'the pick is saved');
    assert.equal(f.scanner.quickAddable(item), false);
    let scope;
    if (where === 'list') { f.scanner.closeDetails(); f.scanner.showReview(); await settle(); scope = f.scanner.dialog.querySelector('.dr-scan-review-list'); }
    else { f.scanner.renderDetails(); await settle(); scope = f.sheet(); }
    const sell = scope.querySelector('[data-scan-sell]');
    assert.ok(sell, `Sell after Right (${where})`);
    if (where === 'list') {
      const addLink = [...scope.querySelectorAll('button')].find(b => b.textContent === 'Add to collection');
      assert.ok(addLink && (sell.compareDocumentPosition(addLink) & f.w.Node.DOCUMENT_POSITION_FOLLOWING), 'above its Add');
    }
    sell.click(); await settle(); await settle();
    assert.equal(f.of('/owner/recognition-intake').length, 1, `one add (${where})`);
    assert.equal(f.of('/inventory/inv-1/sell').length, 1, `sold (${where})`);
    assert.equal(f.of('/feedback').length, 1, 'the saved pick is not sent twice');
    assert.equal(item.status, 'added');
    f.finish(); checks++;
  }
  // 12 Dec 2026 (24-J's recording review, 375x812): Sell sits right under the card's name and price, in the sheet and
  // on the list tile, above the details, the version tiles and Add.
  {
    const f = await cameraSheet({module: 'real', ready: async () => SELL});
    const block = f.sheet().querySelector('[data-scan-sell]').closest('.dr-scan-sell');
    assert.ok(block.previousElementSibling.classList.contains('dr-scan-detail-identity'), 'sheet: right under the name and price');
    for (const later of ['.dr-scan-choices', '[data-not-this-card]', '[data-details-save]']) {
      const node = f.sheet().querySelector(later);
      if (node) assert.ok(block.compareDocumentPosition(node) & f.w.Node.DOCUMENT_POSITION_FOLLOWING, `sheet: above ${later}`);
    }
    f.scanner.closeDetails(); await f.scanner.showReview(); await settle();
    const tile = f.w.document.querySelector('.dr-scan-review-item [data-scan-sell]');
    assert.ok(tile, 'the list tile offers Sell');
    const slot = tile.closest('.dr-scan-sell-slot');
    assert.ok(slot && slot.previousElementSibling.classList.contains('dr-scan-card-value'), 'tile: right under the price');
    assert.ok(slot.compareDocumentPosition(slot.parentElement.querySelector('dl')) & f.w.Node.DOCUMENT_POSITION_FOLLOWING,
      'tile: above the details');
    f.finish(); checks++;
  }
  // The redraw on Sell keeps the block where it was on screen (it used to jump: the shorter sheet could not keep its
  // scroll, and Undo landed under the thumb). jsdom has no layout, so the block's place on screen is faked: it moves
  // up 57 px when the sheet is redrawn; the sheet scrolls back by the same 57 px.
  {
    const f = await cameraSheet({module: 'real', ready: async () => ({...SELL, grace_seconds: 1})});
    const content = () => f.sheet().querySelector('.dr-scan-details-content');
    content().scrollTop = 100;
    let redrawn = false;
    const original = f.w.HTMLElement.prototype.getBoundingClientRect;
    f.w.HTMLElement.prototype.getBoundingClientRect = function () {
      if (this.classList.contains('dr-scan-sell')) return {top: redrawn ? 343 : 400, bottom: 0, left: 0, right: 0, width: 0, height: 0};
      if (this.classList.contains('dr-scan-details-content')) return {top: 100, bottom: 0, left: 0, right: 0, width: 0, height: 0};
      return original.call(this);
    };
    const render = f.scanner.renderDetails.bind(f.scanner);
    f.scanner.renderDetails = () => { render(); redrawn = true; };
    f.sheet().querySelector('[data-scan-sell]').click(); await settle();
    assert.match(f.sheet().textContent, /Going on sale/);
    assert.equal(content().scrollTop, 43, 'the sheet keeps the block in place: 100 - 57');
    f.sheet().querySelector('[data-scan-sell-undo]').click(); await settle();
    f.finish(); checks++;
  }
  // 12 Dec 2026 (Garp OP12-056, run 78d9d0ae): the sheet's picks were library printings (no catalogue id), and the sheet
  // showed neither Sell nor why. A library printing is asked for by its supplier identity: the server answers it as the
  // catalogue card it is verified to (Sell, here with no price yet), or NOT_IN_CATALOGUE, which the block says.
  {
    const ref = n => ({provider: 'Bandai Official', system_code: 'ONE_PIECE_CARD_GAME', language: 'Japanese', provider_id: `OP12-056_p${n}`});
    const library = n => ({id: `candidate-${n}`, catalogue_id: null, rank: n === 2 ? 1 : 2, score: 0.6, source_kind: 'PROVIDER',
      provider: 'Bandai Official', provider_id: `OP12-056_p${n}`, reference_selection: ref(n),
      candidate_snapshot: {name: 'モンキー・D・ガープ', game: 'One Piece', card_number: 'OP12-056', language: 'Japanese',
        variant: `OP12-056_p${n}`, product_type: 'CARD'}});
    const result = () => ({run: {id: 'run-1', decision: 'NEEDS_REVIEW', top_catalogue_id: null, risk_flags: [],
      ai_observation: {object_type: 'CARD', game: 'One Piece', language: 'Japanese', name_guess: 'モンキー・D・ガープ', card_number: ''}},
      candidates: [library(2), library(1)]});
    const asked = [];
    const ready = async body => { asked.push(body);
      return body.reference?.provider_id === 'OP12-056_p2' || body.catalogue_id === 'card-9'
        ? {offer: 'SELL', catalogue_id: 'card-9', price_minor: null, condition: 'Near Mint', missing: ['price'], picture: 'NONE', grace_seconds: 0}
        : {offer: 'ADD_ONLY', reasons: ['NOT_IN_CATALOGUE'], missing: [], catalogue_id: null}; };
    const f = await cameraSheet({module: 'real', ready, result});
    assert.deepEqual(asked[0].reference, ref(2), 'asked by the library printing');
    assert.equal(asked[0].catalogue_id, undefined);
    const open = f.sheet().querySelector('[data-scan-sell="open"]');
    assert.ok(open, 'Sell on a library pick verified to a catalogue card');
    assert.equal(open.textContent, 'Sell · set price');
    open.click(); await settle();
    const input = f.sheet().querySelector('.dr-scan-sell-price input'); input.value = '45'; input.dispatchEvent(new f.w.Event('input'));
    f.sheet().querySelector('[data-scan-sell="true"]').click(); await settle(); await settle();
    assert.equal(f.intakes.length, 1, 'one add');
    assert.equal(f.intakes[0].selected_catalogue_id, 'card-9', 'added as the catalogue card it is verified to');
    assert.equal(f.of('/inventory/inv-1/sell').length, 1, 'sold');
    f.finish(); checks++;
    // With TCG_SCAN_SELL_LIBRARY_ENABLED the server answers an unlinked library printing as SELL with no catalogue card
    // yet: the tile says there's no value, and the tap makes the card (add-from-library), adds it and sells it.
    {
      const made = [];
      const libReady = async body => { made.push(body);
        return {offer: 'SELL', catalogue_id: null, creates_catalogue_card: true, no_value_yet: true, price_minor: null,
          condition: 'Near Mint', missing: ['price'], picture: 'READY', grace_seconds: 0, reasons: ['VERSION_TAPPED']}; };
      const h = await cameraSheet({module: 'real', ready: libReady, result: () => ({...result(), candidates: [library(1)]})});
      assert.match(h.sheet().querySelector('.dr-scan-sell-no-value')?.textContent || '', /No value yet for this card \(new to our catalogue\)/);
      h.sheet().querySelector('[data-scan-sell="open"]').click(); await settle();
      const price = h.sheet().querySelector('.dr-scan-sell-price input'); price.value = '30'; price.dispatchEvent(new h.w.Event('input'));
      h.sheet().querySelector('[data-scan-sell="true"]').click(); await settle(); await settle();
      assert.ok(made.length >= 2 && made.every(b => b.reference?.provider_id === 'OP12-056_p1'), 'asked by the library printing each time');
      assert.equal(h.selects.length, 1, 'the card is made once, the way Add makes it');
      assert.deepEqual(h.selects[0], ref(1));
      assert.equal(h.intakes.length, 1); assert.equal(h.intakes[0].selected_catalogue_id, 'card-new');
      assert.equal(h.of('/inventory/inv-1/sell').length, 1, 'sold as the new card');
      h.finish(); checks++;
    }
    // An unmapped library printing: the block says why, never nothing.
    const g = await cameraSheet({module: 'real', ready, result: () => ({...result(), candidates: [library(1)]})});
    assert.equal(g.sheet().querySelector('[data-scan-sell]'), null);
    assert.match(g.sheet().querySelector('.dr-scan-sell-why')?.textContent || '', /isn't in our catalogue for selling yet/);
    g.finish(); checks++;
  }
  // 13 Dec 2026 (owner's live test, run eca684f6, ST26-005): no value, so the tile asks for a price. Typing it must
  // enable Sell and the tap must sell at that price, whether typed "12.50", "£12.50" or "12,50" (a comma keyboard).
  for (const [typed, minor] of [['12.50', 1250], ['£12.50', 1250], ['12,50', 1250], ['3', 300]]) {
    const noValue = async () => ({offer: 'SELL', catalogue_id: 'card-1', price_minor: null, condition: 'Near Mint',
      missing: ['price'], picture: 'READY', grace_seconds: 0, options: {finish: [], language: []}});
    const f = await cameraSheet({module: 'real', ready: noValue});
    const open = f.sheet().querySelector('[data-scan-sell="open"]');
    assert.equal(open.textContent, 'Sell · set price');
    open.click(); await settle();
    const input = f.sheet().querySelector('.dr-scan-sell-price input');
    const sell = () => f.sheet().querySelector('[data-scan-sell="true"]');
    assert.equal(sell().disabled, true, 'greyed until a price is typed');
    for (let i = 1; i <= typed.length; i++) {                // one keystroke at a time, as a phone types
      input.value = typed.slice(0, i); input.dispatchEvent(new f.w.Event('input', {bubbles: true}));
    }
    assert.equal(sell().disabled, false, `Sell enabled after typing ${typed}`);
    assert.equal(sell().textContent, `Sell for £${(minor / 100).toFixed(2)}`);
    sell().click(); await settle(); await settle();
    const sold = f.of('/inventory/inv-1/sell');
    assert.equal(sold.length, 1, `sold after typing ${typed}`);
    assert.equal(JSON.parse(sold[0].body).store_price_minor, minor);
    f.finish(); checks++;
  }
  // 13 Dec 2026 (owner's live test, run 89417c8d): his exact case end to end. One printing (ST26-005 Foil, no catalogue
  // language, no value): scan -> sheet -> "Sell · set price" -> type 12.50 -> Sell -> sold as the recognised card. No
  // version choice after the tap; the copy is read back from the route's real {item, copies} answer.
  {
    const st26 = () => ({run: {id: 'run-st26', decision: 'NEEDS_REVIEW', top_catalogue_id: 'card-1', risk_flags: [],
      ai_observation: {object_type: 'CARD', game: 'One Piece', language: 'English', name_guess: 'Monkey.D.Luffy', card_number: 'ST29-005'}},
      candidates: [card(1, {candidate_snapshot: {name: 'Monkey.D.Luffy (ST26-005)', game: 'One Piece',
        set_name: 'Starter Deck 26: PURPLE/BLACK Monkey.D.Luffy', card_number: 'ST26-005', language: 'English',
        variant: 'Foil', product_type: 'CARD'}, market_value_minor: null})]});
    const asked = [];
    const single = async body => { asked.push(body); return {offer: 'SELL', catalogue_id: 'card-1', price_minor: null,
      condition: 'Near Mint', missing: ['price'], picture: 'READY', grace_seconds: 0, reasons: ['SINGLE_PRINTING'],
      options: {finish: [], language: []}}; };
    const f = await cameraSheet({module: 'real', ready: single, result: st26});
    f.sheet().querySelector('[data-scan-sell="open"]').click(); await settle();
    const input = f.sheet().querySelector('.dr-scan-sell-price input');
    input.value = '12.50'; input.dispatchEvent(new f.w.Event('input', {bubbles: true}));
    f.sheet().querySelector('[data-scan-sell="true"]').click(); await settle(); await settle(); await settle();
    assert.ok(asked.every(body => body.catalogue_id === 'card-1'), 'the ready check asks about the recognised card');
    assert.equal(f.intakes.length, 1, 'added once');
    assert.equal(f.of('/owner/inventory/inv-1').length >= 1, true, 'the copy is read back');
    const sold = f.of('/inventory/inv-1/sell');
    assert.equal(sold.length, 1, 'sold with no version step');
    assert.deepEqual({price: JSON.parse(sold[0].body).store_price_minor, version: JSON.parse(sold[0].body).version},
      {price: 1250, version: 3}, 'at the typed price, on the copy as saved');
    assert.doesNotMatch(f.sheet().textContent, /choose the version|not put on sale/);
    assert.match(f.sheet().textContent, /On sale at £12\.50/);
    f.finish(); checks++;
  }
  // 13 Dec 2026 (owner's live test, run 9cc1446a): the add worked, then the API restarted and the sale step failed.
  // (a) a temporary failure (no status / 5xx) is tried once more and sells; (b) failing twice leaves the copy added
  // with "Try again", which sells that same copy with no second add; (c) a refusal (4xx) is not retried.
  {
    const fast = async () => ({...SELL, grace_seconds: 0});
    const f = await cameraSheet({module: 'real', ready: fast, sellFails: [{status: 502}]});
    f.sheet().querySelector('[data-scan-sell]').click();
    await new Promise(r => setTimeout(r, 1700)); await settle(); await settle();
    assert.equal(f.of('/inventory/inv-1/sell').length, 2, 'a 502 is tried once more');
    assert.equal(f.of('/owner/recognition-intake').length, 1, 'one add');
    assert.match(f.sheet().textContent, /On sale at £12\.50/);
    f.finish(); checks++;

    const g = await cameraSheet({module: 'real', ready: fast, sellFails: [{}, {}]});
    g.sheet().querySelector('[data-scan-sell]').click();
    await new Promise(r => setTimeout(r, 1700)); await settle(); await settle();
    const again = g.sheet().querySelector('[data-scan-sell-retry]');
    assert.ok(again, 'Try again after the sale step failed twice');
    assert.match(g.sheet().textContent, /in your collection, not on sale yet/);
    again.click(); await settle(); await settle();
    assert.equal(g.of('/owner/recognition-intake').length, 1, 'Try again never adds a second copy');
    assert.equal(g.of('/inventory/inv-1/sell').length, 3);
    assert.match(g.sheet().textContent, /On sale at £12\.50/);
    g.finish(); checks++;

    const h = await cameraSheet({module: 'real', ready: fast, sellFails: [{status: 409, message: 'Version changed'}]});
    h.sheet().querySelector('[data-scan-sell]').click(); await settle(); await settle();
    assert.equal(h.of('/inventory/inv-1/sell').length, 1, 'a 4xx is not retried');
    assert.ok(h.sheet().querySelector('[data-scan-sell-retry]'));
    h.finish(); checks++;
  }
  console.log(`Scan sell on the camera sheet: ${checks} off, sell, hold-and-undo, version-tap, placement and scroll checks passed.`);
})().catch(error => { console.error(error); process.exit(1); });
