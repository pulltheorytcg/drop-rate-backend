/* Owner decision, 6 Dec 2026: Korean cards are recognised only. The scan names the card
   ("Korean Tauros 067/083"), says it can't be added for sale yet, and never adds it.
   The real scanner runs in jsdom; only the network is a fake. */
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const base = path.join(__dirname, '../../backend/app/static');
const source = fs.readFileSync(path.join(base, 'scanner-flow.js'), 'utf8');
const priceSource = fs.readFileSync(path.join(base, 'reference-value-display.js'), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));
async function settle() { for (let i = 0; i < 12; i++) await tick(); }
let checks = 0;

(async () => {
  const dom = new JSDOM('<button id="launch">Scan</button>', {url: 'https://example.test', runScripts: 'outside-only', pretendToBeVisual: true});
  const w = dom.window;
  w.HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  w.HTMLDialogElement.prototype.close = function () { this.open = false; };
  w.HTMLMediaElement.prototype.play = async () => {};
  w.URL.createObjectURL = () => 'blob:preview'; w.URL.revokeObjectURL = () => {};
  w.fetch = async () => ({ok: false});
  w.eval(priceSource); w.eval(source);
  const calls = [];
  const scan = {run: {id: 'run-1', decision: 'NEEDS_REVIEW', top_catalogue_id: 'jp-1', risk_flags: ['KOREAN_RECOGNISE_ONLY'],
    ai_observation: {object_type: 'CARD', game: 'Pokemon', language: 'Korean', name_guess: '켄타로스',
      name_english_guess: 'Tauros', name_english_confidence: 0.95, card_number: '067/083'}},
    candidates: [{id: 'c1', catalogue_id: 'jp-1', rank: 1, score: 0.9, source_kind: 'CATALOGUE',
      candidate_snapshot: {name: 'ケンタロス', game: 'Pokemon', card_number: '067/083', language: 'Japanese', product_type: 'CARD'}}]};
  const scanner = new w.DropRateScanner.Scanner({role: 'seller', session: () => ({access_token: 't', user: {id: 'a'}}),
    request: async url => { calls.push(url); return url.endsWith('/resolve') ? scan : {}; },
    afterSave: async () => {}, viewInventory: () => {}});
  await scanner.recognise('data:image/jpeg;base64,AA==');
  const item = scanner.items[0];
  scanner.render();
  assert.match(scanner.find('.dr-scan-tile').textContent, /Korean Tauros 067\/083/); checks += 1;
  assert.match(scanner.find('.dr-scan-tile').textContent, /Recognised only · not for sale/); checks += 1;
  assert.equal(scanner.ready(item), false); assert.equal(scanner.quickAddable(item), false); checks += 1;
  // 7 Dec 2026: never the Japanese printing's picture on a Korean scan; a placeholder labelled Korean.
  const tileArt = scanner.find('.dr-scan-tile .dr-scan-korean-art');
  assert.ok(tileArt, 'Korean placeholder'); assert.equal(tileArt.querySelector('img'), null, 'no picture');
  assert.match(tileArt.textContent, /Korean card · no picture yet/); checks += 1;
  scanner.showReview(); await settle();
  assert.equal(scanner.dialog.querySelector('[data-quick-add]'), null, 'no Add');
  const rowButtons = [...scanner.dialog.querySelectorAll('.dr-scan-review-body button')].map(b => b.textContent);
  assert.ok(!rowButtons.includes('Confirm match') && !rowButtons.includes('Add to collection'), 'no dead Add on the row');
  assert.ok(scanner.dialog.querySelector('[data-korean-details]'), 'details stay viewable');
  assert.equal(scanner.dialog.querySelector('.dr-scan-review-thumb img'), null, 'no Japanese picture in the review');
  assert.equal(scanner.find('[data-action="save"]').textContent, "Korean cards can't be added yet");
  assert.equal(scanner.find('[data-action="save"]').disabled, true); checks += 1;
  assert.match(scanner.dialog.textContent, /Korean cards are recognised only: they can't be added for sale yet\./); checks += 1;
  scanner.openDetails(item); await settle();
  assert.equal(scanner.details.querySelector('[data-details-save]').disabled, true, 'the sheet cannot add it');
  assert.equal(scanner.details.querySelector('[data-details-save]').hidden, true, 'no dead Add in the sheet');
  const sheetArt = [...scanner.details.querySelectorAll('.dr-scan-detail-thumb')];
  assert.ok(sheetArt.some(a => a.classList.contains('dr-scan-korean-art')), 'Korean placeholder in the sheet');
  assert.ok(sheetArt.every(a => a.classList.contains('dr-scan-korean-art') || a.querySelector('.dr-scan-capture-label:not([hidden])')), 'only his own photo, never the Japanese picture');
  assert.match(scanner.details.querySelector('.dr-scan-detail-message').textContent, /recognised only/); checks += 1;
  await scanner.saveAll(); await settle();
  assert.equal(calls.filter(url => url.endsWith('/owner/recognition-intake')).length, 0, 'never saved'); checks += 1;
  // A Korean printing's own picture is shown when we hold one.
  const own = {...item, selected: {catalogue_id: 'ko-1', candidate_snapshot: {name: 'Tauros', language: 'Korean', card_number: '067/083'}}};
  assert.equal(scanner.thumb(own, 'x', own.selected).classList.contains('dr-scan-korean-art'), false); checks += 1;
  // The Japanese printing's price never shows on a Korean scan.
  assert.doesNotMatch(scanner.find('.dr-scan-tile').textContent, /£/); checks += 1;
  scanner.destroy();

  // Owner, 7 Dec 2026: with TCG_KOREAN_COLLECTION_ENABLED the server flags KOREAN_COLLECTION_ONLY: the card
  // can be kept (Add works and sends the intake), no price, the Korean placeholder, never "for sale".
  const keepScan = JSON.parse(JSON.stringify(scan));
  keepScan.run.risk_flags = ['KOREAN_COLLECTION_ONLY'];
  keepScan.candidates[0].market_value_minor = 512;
  const keepCalls = [];
  const keeper = new w.DropRateScanner.Scanner({role: 'seller', session: () => ({access_token: 't', user: {id: 'a'}}),
    request: async (url, options) => { keepCalls.push(url); return url.endsWith('/resolve') ? keepScan
      : url.endsWith('/owner/recognition-intake') ? {inventory: {id: 'inv-k', status: 'DRAFT', sale_intent: 'PERSONAL_COLLECTION'}} : {}; },
    afterSave: async () => {}, viewInventory: () => {}});
  await keeper.recognise('data:image/jpeg;base64,AA==');
  const kept = keeper.items[0];
  keeper.render();
  assert.match(keeper.find('.dr-scan-tile').textContent, /Korean · keep only, not for sale/); checks += 1;
  assert.doesNotMatch(keeper.find('.dr-scan-tile').textContent, /£5\.12/, 'no borrowed price'); checks += 1;
  assert.ok(keeper.find('.dr-scan-tile .dr-scan-korean-art'), 'still the Korean placeholder'); checks += 1;
  assert.equal(keeper.quickAddable(kept), true); checks += 1;
  keeper.showReview(); await settle();
  assert.match(keeper.dialog.textContent, /Korean cards can be kept in your collection but not sold on Drop Rate yet/); checks += 1;
  assert.doesNotMatch(keeper.dialog.textContent, /recognised only/); checks += 1;
  keeper.openDetails(kept); await settle();
  const keepSave = keeper.details.querySelector('[data-details-save]');
  assert.equal(keepSave.hidden, false);
  assert.match(keeper.details.textContent, /Add keeps this card in your collection as Korean/);
  assert.doesNotMatch(keeper.details.textContent, /Add confirms this is your item/, 'no contradiction'); checks += 1;
  assert.match(keeper.details.querySelector('.dr-scan-result-value').textContent, /No price yet · Korean/); checks += 1;
  assert.equal(keeper.totals().value, null, 'no value counted'); checks += 1;
  keeper.destroy(); w.close();
  console.log(`Korean (owner 6 + 7 Dec): ${checks} naming, keep, no-price, no-sale and no-save checks passed.`);
})().catch(error => { console.error(error); process.exit(1); });
