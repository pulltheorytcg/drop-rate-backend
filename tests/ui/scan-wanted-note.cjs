/* Plan 31 (13 Dec 2026): "Buyers are looking for this one" on the scanner's result tile. The real scanner and the
   real scan-wanted.js run in jsdom; only the network is a fake.
   - Without scan-wanted.js the review list is exactly as before and no wanted question is asked.
   - A wanted card gets one text line under its price, asked once per card, by catalogue card and/or the printing
     the scan names; Add is drawn at once, never waits for the answer and stays a plain Add (no extra step).
   - "Not wanted" or a failing answer shows nothing. */
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const base = path.join(__dirname, '../../backend/app/static');
const source = fs.readFileSync(path.join(base, 'scanner-flow.js'), 'utf8');
const priceSource = fs.readFileSync(path.join(base, 'reference-value-display.js'), 'utf8');
const wantedSource = fs.readFileSync(path.join(base, 'scan-wanted.js'), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));
async function settle() { for (let i = 0; i < 20; i++) await tick(); await new Promise(r => setTimeout(r, 5)); for (let i = 0; i < 20; i++) await tick(); }
let checks = 0;

const card = {id: 'candidate-1', catalogue_id: 'card-1', rank: 1, score: 0.97, source_kind: 'CATALOGUE',
  market_value_minor: 3720, market_value_source: 'CARDMARKET_ESTIMATE', pricing_updated_at: '2026-12-12T01:41:04Z',
  image_url: 'https://example.test/card-1.png',
  reference_selection: {provider: 'TCGdex', system_code: 'POKEMON_TCG', language: 'Japanese', provider_id: 'SV8a-206'},
  candidate_snapshot: {name: 'Glaceon ex', game: 'Pokemon', set_name: 'Terastal Festival ex', card_number: '206/187',
    language: 'Japanese', variant: 'Normal', product_type: 'CARD'}};
const scan = () => ({run: {id: 'run-1', decision: 'NEEDS_REVIEW', top_catalogue_id: 'card-1', risk_flags: [],
  ai_observation: {object_type: 'CARD', game: 'Pokemon', language: 'Japanese', name_guess: 'Glaceon ex', card_number: '206/187'}},
  candidates: [card]});

function fixture({module = false, answer = async () => ({wanted: false})} = {}) {
  const dom = new JSDOM('<button id="launch">Scan</button>', {url: 'https://example.test', runScripts: 'outside-only', pretendToBeVisual: true});
  const w = dom.window;
  w.HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  w.HTMLDialogElement.prototype.close = function () { this.open = false; };
  w.HTMLMediaElement.prototype.play = async () => {};
  w.URL.createObjectURL = () => 'blob:preview'; w.URL.revokeObjectURL = () => {};
  w.fetch = async () => ({ok: false});
  w.eval(priceSource); w.eval(source);
  if (module) w.eval(wantedSource);
  const calls = [];
  const scanner = new w.DropRateScanner.Scanner({role: 'seller',
    session: () => ({access_token: 'test-token', user: {id: 'account-a'}}),
    request: async (url, options = {}) => {
      calls.push({url, ...options});
      if (url.endsWith('/resolve')) return scan();
      if (url.startsWith('/api/v1/wanted/check?')) return answer(url);
      return {};
    },
    afterSave: async () => {}, viewInventory: () => {}});
  const wanted = () => calls.filter(call => call.url.startsWith('/api/v1/wanted/check?'));
  const list = () => scanner.dialog.querySelector('.dr-scan-review-list');
  return {w, scanner, calls, wanted, list, finish: () => { scanner.destroy(); w.close(); }};
}

async function review(options) {
  const f = fixture(options);
  await f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
  f.scanner.showReview(); await settle();
  return f;
}

(async () => {
  // Without the module: the same markup as a "not wanted" answer, and no wanted question at all.
  {
    const off = await review({});
    const html = off.list().innerHTML;
    assert.equal(off.wanted().length, 0);
    off.finish();
    const no = await review({module: true});
    assert.equal(no.list().innerHTML.replace(/ data-scan-wanted="true"/g, ''), html, 'not wanted: the tile is exactly as before');
    assert.equal(no.wanted().length, 1);
    no.finish();
    checks += 1;
  }
  // Wanted: one text line under the price, the question names the catalogue card and the exact printing, once.
  {
    let release;
    const pending = new Promise(resolve => { release = resolve; });
    const f = await review({module: true, answer: async () => { await pending; return {wanted: true,
      note: 'Buyers are looking for this one', price_minor: 3720, reasons: ['UK price up 10%']}; }});
    // Add is drawn and usable before the answer arrives.
    const add = f.list().querySelector('[data-quick-add]');
    assert.ok(add && !add.disabled, 'Add never waits for the wanted check');
    assert.equal(f.list().querySelector('[data-scan-wanted]'), null);
    release(); await settle();
    const note = f.list().querySelector('[data-scan-wanted]');
    assert.ok(note, 'the wanted line shows once the answer is in');
    assert.equal(note.textContent, 'Buyers are looking for this one · going price £37.20');
    assert.equal(note.tagName, 'P');
    assert.equal(note.querySelector('button, a, input'), null, 'text only, never a control');
    const url = f.wanted()[0].url;
    for (const part of ['catalogue_id=card-1', 'system_code=POKEMON_TCG', 'language=Japanese', 'provider_id=SV8a-206'])
      assert.ok(url.includes(part), url);
    const tile = f.list().querySelector('[data-quick-add]');
    assert.ok(tile && !tile.disabled, 'Add is still the plain Add');
    f.scanner.renderReview(); await settle();
    assert.equal(f.wanted().length, 1, 'asked once per card, not on every redraw');
    assert.ok(f.list().querySelector('[data-scan-wanted]'));
    f.finish();
    checks += 1;
  }
  // A failing answer shows nothing and never breaks the tile.
  {
    const f = await review({module: true, answer: async () => { throw new Error('down'); }});
    assert.equal(f.list().querySelector('[data-scan-wanted]'), null);
    assert.ok(f.list().querySelector('[data-quick-add]'));
    f.finish();
    checks += 1;
  }
  console.log(`Scan wanted note: ${checks} off, wanted and failing scenarios passed.`);
})().catch(error => { console.error(error); process.exit(1); });
