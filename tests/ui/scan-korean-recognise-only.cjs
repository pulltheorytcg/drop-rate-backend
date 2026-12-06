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
  scanner.showReview(); await settle();
  assert.equal(scanner.dialog.querySelector('[data-quick-add]'), null, 'no Add');
  assert.match(scanner.dialog.textContent, /Korean cards are recognised only: they can't be added for sale yet\./); checks += 1;
  scanner.openDetails(item); await settle();
  assert.equal(scanner.details.querySelector('[data-details-save]').disabled, true, 'the sheet cannot add it');
  assert.match(scanner.details.querySelector('.dr-scan-detail-message').textContent, /recognised only/); checks += 1;
  await scanner.saveAll(); await settle();
  assert.equal(calls.filter(url => url.endsWith('/owner/recognition-intake')).length, 0, 'never saved'); checks += 1;
  scanner.destroy(); w.close();
  console.log(`Korean recognise-only (owner 6 Dec): ${checks} naming, no-add and no-save checks passed.`);
})().catch(error => { console.error(error); process.exit(1); });
