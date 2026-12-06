/* Phone test 6 Dec 2026: every scan save failed ("Operation violates a data integrity rule")
   while the scanner still counted the cards as "ready". A failed save is now shown as not
   added on the tile and in the progress line, and a retry that works adds it.
   The real scanner runs in jsdom; only the network is a fake. */
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const base = path.join(__dirname, '../../backend/app/static');
const source = fs.readFileSync(path.join(base, 'scanner-flow.js'), 'utf8');
const priceSource = fs.readFileSync(path.join(base, 'reference-value-display.js'), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));
async function settle() { for (let i = 0; i < 20; i++) await tick(); }
let checks = 0;

const card = n => ({id: `candidate-${n}`, catalogue_id: `card-${n}`, rank: 1, score: 0.99, source_kind: 'CATALOGUE',
  image_url: `https://example.test/card-${n}.png`, candidate_snapshot: {name: 'Shanks', game: 'One Piece', set_name: 'Wings of the Captain',
    card_number: 'OP06-007', language: 'English', variant: 'Foil', product_type: 'CARD'}});
const scan = {run: {id: 'run-1', decision: 'EXACT_CANDIDATE', top_catalogue_id: 'card-1', risk_flags: [],
  ai_observation: {object_type: 'CARD', game: 'One Piece', language: 'English', name_guess: 'Shanks', card_number: 'OP06-007'}},
  candidates: [card(1)]};

(async () => {
  const dom = new JSDOM('<button id="launch">Scan</button>', {url: 'https://example.test', runScripts: 'outside-only', pretendToBeVisual: true});
  const w = dom.window;
  w.HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  w.HTMLDialogElement.prototype.close = function () { this.open = false; };
  w.HTMLMediaElement.prototype.play = async () => {};
  w.URL.createObjectURL = () => 'blob:preview'; w.URL.revokeObjectURL = () => {};
  w.fetch = async () => ({ok: false});
  w.eval(priceSource); w.eval(source);
  let failSave = true;
  const scanner = new w.DropRateScanner.Scanner({role: 'seller',
    session: () => ({access_token: 'test-token', user: {id: 'account-a'}}),
    request: async url => {
      if (url.endsWith('/resolve')) return scan;
      if (url.endsWith('/owner/recognition-intake')) {
        if (failSave) { const error = new Error('Operation violates a data integrity rule'); error.status = 409; throw error; }
        return {inventory: {id: 'inv-1', inventory_code: 'INV-1', version: 1}};
      }
      return {};
    },
    afterSave: async () => {}, viewInventory: () => {}});
  await scanner.recognise('data:image/jpeg;base64,AA==');
  const item = scanner.items[0];
  assert.equal(item.status, 'matched');
  assert.match(scanner.progress(), /1 ready/);
  await scanner.saveAll(); await settle();
  assert.equal(item.status, 'save-error');
  assert.match(item.error, /Not added: Operation violates a data integrity rule/);
  assert.match(scanner.progress(), /0 ready · 1 not added/, 'a failed save is never counted as ready');
  scanner.render();
  const tile = scanner.find('.dr-scan-tile');
  assert.ok(tile.classList.contains('save-error'));
  assert.match(tile.textContent, /Not added · tap to see why/);
  checks += 1;
  failSave = false;
  await scanner.saveAll(); await settle();
  assert.equal(item.status, 'added', 'a retry that works adds it');
  assert.doesNotMatch(scanner.progress(), /not added/);
  checks += 1;
  scanner.destroy(); w.close();
  console.log(`Scan save failure (phone test 6 Dec): ${checks} failed-save and retry scenarios passed.`);
})().catch(error => { console.error(error); process.exit(1); });
