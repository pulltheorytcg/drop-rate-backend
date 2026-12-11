/* PSA look-up on a scanned slab, in the scanner's review tile (11 Dec 2026). The real scanner and the real
   psa-scan-check.js run in jsdom; only the network is a fake.
   - A slab tile gets the block once per run: one look-up, the same element on every redraw.
   - Raw cards never get it; without the module, or switched off, the tile is exactly as before.
   - Nothing from PSA enters the scanner's state. */
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const base = path.join(__dirname, '../../backend/app/static');
const source = fs.readFileSync(path.join(base, 'scanner-flow.js'), 'utf8');
const priceSource = fs.readFileSync(path.join(base, 'reference-value-display.js'), 'utf8');
const psaSource = fs.readFileSync(path.join(base, 'psa-scan-check.js'), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));
async function settle() { for (let i = 0; i < 20; i++) await tick(); await new Promise(r => setTimeout(r, 5)); for (let i = 0; i < 20; i++) await tick(); }
let checks = 0;

const SLAB = {recognition_run_id: 'slab-run-1', normalized_provider: 'PSA', normalized_certificate: '12345678',
  normalized_grade: '10', conflicts: [],
  observation: {grader: 'PSA', certificate_number: '12345678', grade: '10', card_name: 'Eevee', card_number: '078',
    set_name: 'SV5a', language: 'Japanese'},
  catalogue_label: {card_name: 'Eevee', card_number: '078', set_name: 'SV5a', language: 'Japanese'}, catalogue_search_seed: '078'};
const RAW = {run: {id: 'run-raw', decision: 'NEEDS_REVIEW', top_catalogue_id: 'card-1', risk_flags: [],
  ai_observation: {object_type: 'CARD', game: 'One Piece', language: 'English', name_guess: 'Helmeppo', card_number: 'OP11-092'}},
  candidates: [{id: 'candidate-1', catalogue_id: 'card-1', rank: 1, score: 0.9, source_kind: 'CATALOGUE',
    candidate_snapshot: {name: 'Helmeppo', game: 'One Piece', card_number: 'OP11-092', language: 'English', product_type: 'CARD'}}]};

function fixture({module = true, psa = async () => ({status: 'OK', fields: [{label: 'Grade', value: 'GEM MT 10'}],
  cert_page_url: 'https://www.psacard.com/cert/12345678'})} = {}) {
  const dom = new JSDOM('<button id="launch">Scan</button>', {url: 'https://example.test', runScripts: 'outside-only', pretendToBeVisual: true});
  const w = dom.window;
  w.HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  w.HTMLDialogElement.prototype.close = function () { this.open = false; };
  w.HTMLMediaElement.prototype.play = async () => {};
  w.URL.createObjectURL = () => 'blob:preview'; w.URL.revokeObjectURL = () => {};
  w.fetch = async () => ({ok: false});
  w.eval(priceSource);
  if (module) w.eval(psaSource);
  w.eval(source);
  const calls = [];
  const scanner = new w.DropRateScanner.Scanner({role: 'seller',
    session: () => ({access_token: 'test-token', user: {id: 'account-a'}}),
    request: async (url, options = {}) => {
      calls.push({url, ...options});
      if (url.endsWith('/grading-certificates/scan')) return SLAB;
      if (url.includes('/slab-suggestions?')) return {items: []};
      if (url.endsWith('/resolve')) return RAW;
      if (url.endsWith('/grader-check/psa/scan')) return psa(JSON.parse(options.body));
      return {};
    },
    afterSave: async () => {}, viewInventory: () => {}});
  const of = suffix => calls.filter(call => call.url.endsWith(suffix));
  const list = () => scanner.dialog.querySelector('.dr-scan-review-list');
  return {w, scanner, calls, of, list, finish: () => { scanner.destroy(); w.close(); }};
}

async function slabReview(options) {
  const f = fixture(options);
  f.scanner.setMode('GRADED');
  await f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
  f.scanner.showReview(); await settle();
  return f;
}

(async () => {
  // A slab tile: one look-up for its run, PSA's fields shown, the same element after redraws.
  {
    const f = await slabReview();
    const block = f.list().querySelector('.dr-psa-check');
    assert.ok(block && !block.hidden, 'the PSA block is shown');
    assert.match(block.textContent, /GEM MT 10/);
    assert.deepEqual(JSON.parse(f.of('/grader-check/psa/scan')[0].body), {run_id: 'slab-run-1'});
    f.scanner.renderReview(); f.scanner.renderReview(); await settle();
    assert.equal(f.list().querySelector('.dr-psa-check'), block, 'the same element on every redraw');
    assert.equal(f.of('/grader-check/psa/scan').length, 1, 'one look-up per run');
    // Nothing from PSA in the scanner's state besides the element itself.
    const item = f.scanner.items[0];
    const state = JSON.stringify({...item, psaCheck: undefined, photo: undefined});
    assert.doesNotMatch(state, /GEM MT|psacard/);
    f.finish(); checks++;
  }
  // Switched off (the server answers with a detail) or no module: hidden or absent, the tile as before.
  {
    const off = await slabReview({psa: async () => { throw Object.assign(new Error('Off'), {status: 404, detail: 'PSA_SCAN_CHECK_OFF'}); }});
    const hidden = off.list().querySelector('.dr-psa-check');
    assert.ok(hidden && hidden.hidden && hidden.textContent === '', 'switched off: hidden and empty');
    const htmlOff = off.list().innerHTML.replace(/<div class="dr-psa-check"[^>]*><\/div>/, '');
    off.finish();
    const none = await slabReview({module: false});
    assert.equal(none.list().querySelector('.dr-psa-check'), null);
    assert.equal(none.of('/grader-check/psa/scan').length, 0);
    assert.equal(none.list().innerHTML, htmlOff, 'otherwise the tile is exactly as before');
    none.finish(); checks++;
  }
  // A raw card never gets it.
  {
    const f = fixture();
    await f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    f.scanner.showReview(); await settle();
    assert.equal(f.list().querySelector('.dr-psa-check'), null);
    assert.equal(f.of('/grader-check/psa/scan').length, 0);
    f.finish(); checks++;
  }
  console.log(`psa-scan-check-tile: ${checks} checks passed`);
})().catch(error => { console.error(error); process.exit(1); });
