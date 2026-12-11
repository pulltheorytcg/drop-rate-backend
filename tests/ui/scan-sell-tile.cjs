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
const scan = () => ({run: {id: 'run-1', decision: 'NEEDS_REVIEW', top_catalogue_id: 'card-1', risk_flags: [],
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
      if (url.endsWith('/owner/inventory/inv-1') && options.method === 'GET') return {catalogue_id: 'card-1', version: 3};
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
    assert.ok(f.list().querySelector('[data-quick-add]'), 'Add stays beside it');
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
  // Several versions: nothing is offered until the seller has chosen one (a version tile adds on tap).
  {
    const asked = [];
    const f = fixture({module: 'real', ready: async body => { asked.push(body); return SELL; }});
    await f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    const item = f.scanner.items[0];
    assert.equal(f.scanner.scanSellBlock(item, 2), null);
    await settle();
    assert.equal(asked.length, 0);
    f.finish(); checks++;
  }
  console.log(`scan-sell-tile: ${checks} checks passed`);
})().catch(error => { console.error(error); process.exit(1); });
