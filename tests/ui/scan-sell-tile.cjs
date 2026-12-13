/* Plan 27 (11 Dec 2026): "Sell for £X" on the scanner's review tile. The real scanner and the real scan-sell.js run in
   jsdom; only the network is a fake.
   - Without scan-sell.js, or with the server answering OFF, the review list is exactly as before (same markup).
   - Add is drawn at once and works while the sell check is still out: it never waits for it.
   - With SELL, Sell adds the card through the tile's own Add (one intake) and sells that copy with its version.
   - A redraw keeps the same sell element, so its Undo keeps running. */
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

const card = (n, extra = {}) => ({id: `candidate-${n}`, catalogue_id: `card-${n}`, rank: n, score: 0.97 - n * 0.01,
  source_kind: 'CATALOGUE', market_value_minor: 1250, market_value_source: 'CARDMARKET_ESTIMATE',
  pricing_updated_at: '2026-12-02T01:41:04Z', image_url: `https://example.test/card-${n}.png`,
  candidate_snapshot: {name: 'Helmeppo', game: 'One Piece', set_name: 'A Fist of Divine Speed', card_number: `OP11-09${n}`,
    language: 'English', variant: 'Foil', product_type: 'CARD'}, ...extra});
let tie = false, savedCatalogue = 'card-1';
const scan = () => tie ? ({run: {id: 'run-1', decision: 'NEEDS_REVIEW', top_catalogue_id: 'card-1', risk_flags: [],
  ai_observation: {object_type: 'CARD', game: 'One Piece', language: 'English', name_guess: 'Helmeppo', card_number: 'OP11-091'}},
  candidates: [card(1, {score: 0.95, candidate_snapshot: {...card(1).candidate_snapshot, card_number: 'OP11-091', variant: 'Foil'}}),
               card(2, {score: 0.95, candidate_snapshot: {...card(1).candidate_snapshot, card_number: 'OP11-091', variant: 'Parallel'}})]}) : ({run: {id: 'run-1', decision: 'NEEDS_REVIEW', top_catalogue_id: 'card-1', risk_flags: [],
  ai_observation: {object_type: 'CARD', game: 'One Piece', language: 'English', name_guess: 'Helmeppo', card_number: 'OP11-091'}},
  candidates: [card(1), card(2)]});

function fixture({module = null, ready = async () => ({offer: 'OFF', reasons: ['FLAG_OFF'], missing: []})} = {}) {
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
  const calls = [];
  const scanner = new w.DropRateScanner.Scanner({role: 'seller',
    session: () => ({access_token: 'test-token', user: {id: 'account-a'}}),
    request: async (url, options = {}) => {
      calls.push({url, ...options});
      if (url.endsWith('/resolve')) return scan();
      if (url.endsWith('/scan-sell/ready')) return ready(JSON.parse(options.body));
      if (url.endsWith('/owner/recognition-intake')) return {inventory: {id: 'inv-1', inventory_code: 'INV-1', version: 3}};
      if (url.endsWith('/inv-1/sell')) return {state: 'LIVE', item: {version: 4}};
      // scan-sell.js reads the saved copy back before selling (it must be the version shown).
      if (url.endsWith('/owner/inventory/inv-1') && options.method === 'GET') return {item: {catalogue_id: savedCatalogue, version: 3}, copies: []};
      return {};
    },
    afterSave: async () => {}, viewInventory: () => {}});
  const of = suffix => calls.filter(call => call.url.endsWith(suffix));
  const list = () => scanner.dialog.querySelector('.dr-scan-review-list');
  return {w, scanner, calls, of, list, finish: () => { scanner.destroy(); w.close(); }};
}

async function reviewHtml(options) {
  const f = fixture(options);
  await f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
  f.scanner.showReview(); await settle();
  const html = f.list().innerHTML;
  f.finish();
  return html;
}

const SELL = {offer: 'SELL', catalogue_id: 'card-1', price_minor: 1250, condition: 'Near Mint', missing: [], picture: 'OK',
  grace_seconds: 0};

(async () => {
  // Off: no module, the real module with the server answering OFF, and a module that renders nothing: the same markup.
  {
    const today = await reviewHtml({});
    assert.match(today, /data-quick-add/);
    assert.equal(await reviewHtml({module: 'real'}), today, 'flag off: the tile is exactly as before');
    assert.equal(await reviewHtml({module: () => ({offer: async () => ({offer: 'ADD_ONLY'}), render: () => null})}), today);
    assert.equal(await reviewHtml({module: () => ({offer: async () => { throw new Error('down'); }, render: () => null})}), today);
    checks++;
  }
  // Add never waits: the check is still out (it never answers), Add is there and adds.
  {
    const f = fixture({module: () => ({offer: () => new Promise(() => {}), render: () => { throw new Error('never'); }})});
    await f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    f.scanner.showReview(); await settle();
    const add = f.list().querySelector('[data-quick-add]');
    assert.ok(add && !add.disabled, 'Add is drawn without the sell check');
    add.click(); await settle();
    assert.equal(f.of('/owner/recognition-intake').length, 1);
    assert.equal(f.scanner.items[0].status, 'added');
    f.finish(); checks++;
  }
  // SELL: the suggested card is offered; Sell adds it through the tile's own Add and sells that copy.
  {
    const asked = [];
    const f = fixture({module: 'real', ready: async body => { asked.push(body); return SELL; }});
    await f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    f.scanner.showReview(); await settle();
    assert.deepEqual([asked[0].run_id, asked[0].catalogue_id, asked[0].version_tapped], ['run-1', 'card-1', false]);
    const sell = f.list().querySelector('[data-scan-sell]');
    assert.equal(sell.textContent, 'Sell for £12.50');
    const add = f.list().querySelector('[data-quick-add]');
    assert.ok(add, 'Add stays, as the second button');
    assert.ok(sell.compareDocumentPosition(add) & f.w.Node.DOCUMENT_POSITION_FOLLOWING, 'the sell block is above Add');
    // A redraw keeps the same element.
    f.scanner.renderReview();
    assert.equal(f.list().querySelector('[data-scan-sell]'), sell);
    sell.click(); await settle(); await settle();
    assert.equal(f.of('/owner/recognition-intake').length, 1, 'one add, through the existing save');
    const sold = JSON.parse(f.of('/inventory/inv-1/sell')[0].body);
    assert.deepEqual([sold.version, sold.store_price_minor, sold.origin], [3, 1250, 'SCAN_SELL']);
    assert.match(f.list().textContent, /On sale at £12\.50/);
    assert.equal(f.scanner.items[0].status, 'added');
    f.finish(); checks++;
  }
  // GOING holds Add; Undo re-enables it and nothing is added or sold.
  {
    const f = fixture({module: 'real', ready: async () => ({...SELL, grace_seconds: 1})});
    await f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    f.scanner.showReview(); await settle();
    f.list().querySelector('[data-scan-sell]').click(); await settle();
    assert.equal(f.list().querySelector('[data-quick-add]').disabled, true, 'Add is held in the 10 s window');
    f.list().querySelector('[data-scan-sell-undo]').click(); await settle();
    assert.equal(f.list().querySelector('[data-quick-add]').disabled, false, 'Undo gives Add back');
    await new Promise(r => setTimeout(r, 1100)); await settle();
    assert.equal(f.of('/owner/recognition-intake').length + f.calls.filter(c => c.url.endsWith('/sell')).length, 0);
    assert.notEqual(f.scanner.items[0].status, 'added');
    f.finish(); checks++;
  }
  // VERSIONS: today's version tiles; a tap asks again for that version instead of adding, then offers Sell.
  {
    tie = true;
    const asked = [];
    const f = fixture({module: 'real', ready: async body => { asked.push(body);
      return body.version_tapped ? {...SELL, catalogue_id: body.catalogue_id} : {offer: 'VERSIONS', missing: []}; }});
    await f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    f.scanner.showReview(); await settle();
    const tiles = f.list().querySelectorAll('[data-quick-choice]');
    assert.equal(tiles.length, 2, 'the version tiles, as today');
    const sell = f.list().querySelector('[data-scan-sell="versions"]');
    assert.equal(sell.textContent, 'Sell · choose version', 'Sell is there even with several printings');
    assert.ok(sell.compareDocumentPosition(tiles[0]) & f.w.Node.DOCUMENT_POSITION_FOLLOWING, 'Sell is above the version tiles');
    tiles[1].click(); await settle();
    assert.equal(f.of('/owner/recognition-intake').length, 0, 'the tap did not add');
    assert.deepEqual([asked[1].catalogue_id, asked[1].version_tapped], ['card-2', true]);
    assert.ok(f.list().querySelector('[data-scan-sell]'), 'then Sell for the tapped version');
    f.finish(); tie = false; checks++;
  }
  // VERSIONS, Sell tapped: the printings open in place with their prices; the tapped one goes into the 10 s window
  // (Add and the scanner's own tiles are held), then is added as that printing and sold at its own price.
  {
    tie = true; savedCatalogue = 'card-2';
    const versions = [{catalogue_id: 'card-1', label: 'A Fist of Divine Speed · English · Foil', price_minor: 1250},
                      {catalogue_id: 'card-2', label: 'A Fist of Divine Speed · English · Parallel', price_minor: 4000}];
    const f = fixture({module: 'real', ready: async body => body.version_tapped
      ? {...SELL, catalogue_id: body.catalogue_id, price_minor: body.catalogue_id === 'card-2' ? 4000 : 1250, grace_seconds: 1}
      : {offer: 'VERSIONS', reasons: ['PRINTING_NOT_CERTAIN'], missing: [], catalogue_id: 'card-1', versions}});
    await f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    f.scanner.showReview(); await settle();
    f.list().querySelector('[data-scan-sell="versions"]').click(); await settle();
    const prices = [...f.list().querySelectorAll('[data-scan-sell-version]')].map(t => t.querySelector('.dr-scan-sell-version-price').textContent);
    assert.deepEqual(prices, ['£12.50', '£40.00']);
    assert.equal(f.of('/owner/recognition-intake').length, 0, 'opening the printings adds nothing');
    f.list().querySelector('[data-scan-sell-version="card-2"]').click(); await settle();
    assert.match(f.list().textContent, /Going on sale: A Fist of Divine Speed · English · Parallel at £40\.00/);
    assert.equal(f.list().querySelector('[data-quick-choice]').disabled, true, 'the scanner tiles are held in the window');
    await new Promise(r => setTimeout(r, 1100)); await settle(); await settle();
    assert.equal(f.of('/owner/recognition-intake').length, 1, 'one add');
    const sold = JSON.parse(f.of('/inventory/inv-1/sell')[0].body);
    assert.deepEqual([sold.store_price_minor, sold.origin], [4000, 'SCAN_SELL']);
    assert.match(f.of('/owner/recognition-intake')[0].body, /card-2/, 'added as the tapped printing');
    assert.match(f.list().textContent, /On sale at £40\.00 \(A Fist of Divine Speed · English · Parallel\)/);
    f.finish(); tie = false; savedCatalogue = 'card-1'; checks++;
  }
  // ADD_ONLY and OFF for this account: one line above Add, which stays and adds as before.
  {
    for (const [answer, text] of [[{offer: 'ADD_ONLY', reasons: ['GRADED_SLAB']}, /Graded slabs/],
                                  [{offer: 'OFF', reasons: ['NOT_FOR_THIS_ACCOUNT']}, /this account yet/]]) {
      const f = fixture({module: 'real', ready: async () => ({missing: [], ...answer})});
      await f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
      f.scanner.showReview(); await settle();
      const why = f.list().querySelector('[data-scan-sell-why]');
      assert.match(why.textContent, text);
      const add = f.list().querySelector('[data-quick-add]');
      assert.ok(add && !add.disabled, 'Add stays');
      assert.ok(why.compareDocumentPosition(add) & f.w.Node.DOCUMENT_POSITION_FOLLOWING, 'the reason is above Add');
      assert.equal(f.list().querySelector('[data-scan-sell]'), null);
      add.click(); await settle();
      assert.equal(f.of('/owner/recognition-intake').length, 1);
      f.finish(); checks++;
    }
  }
  // VERSIONS, then the tapped version is not SELL: it adds as the tap did before.
  {
    tie = true;
    const f = fixture({module: 'real', ready: async body => body.version_tapped ? {offer: 'ADD_ONLY'} : {offer: 'VERSIONS'}});
    await f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    f.scanner.showReview(); await settle();
    f.list().querySelectorAll('[data-quick-choice]')[0].click(); await settle();
    assert.equal(f.of('/owner/recognition-intake').length, 1);
    f.finish(); tie = false; checks++;
  }
  // add() with the same card's other printing (picked on the block's chips): added by catalogue id, as a search pick.
  {
    const f = fixture({});
    await f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    const item = f.scanner.items[0];
    const saved = await f.scanner.addForSell(item, item.suggested, 'card-9');
    assert.deepEqual([saved.inventory_id, saved.version], ['inv-1', 3]);
    const feedback = JSON.parse(f.of('/feedback')[0].body);
    assert.deepEqual([feedback.outcome, feedback.selected_catalogue_id], ['CORRECTED_BY_SEARCH', 'card-9']);
    assert.equal(f.of('/owner/recognition-intake').length, 1);
    f.finish(); checks++;
  }
  console.log(`scan-sell-tile: ${checks} checks passed`);
})().catch(error => { console.error(error); process.exit(1); });
