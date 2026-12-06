/* Night video review, 6 Dec 2026.
   (4) Pikachu: the catalogue keeps Base Set Pikachu as "58"; read "58/102", the sheet warned
       "not the number read" on a right answer and cost him about 25 s. Same number now.
   (6) Mega Zygarde: a search answer redrew the list as he tapped, and Mega Manectric was saved.
       A touch that starts within 350 ms of the list being redrawn is not taken as a choice.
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

function fixture(scanResult, rows = []) {
  const dom = new JSDOM('<button id="launch">Scan</button>', {url: 'https://example.test', runScripts: 'outside-only', pretendToBeVisual: true});
  const w = dom.window;
  w.HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  w.HTMLDialogElement.prototype.close = function () { this.open = false; };
  w.HTMLMediaElement.prototype.play = async () => {};
  w.URL.createObjectURL = () => 'blob:preview'; w.URL.revokeObjectURL = () => {};
  w.fetch = async () => ({ok: false});
  w.eval(priceSource); w.eval(source);
  const calls = [];
  const scanner = new w.DropRateScanner.Scanner({role: 'seller',
    session: () => ({access_token: 'test-token', user: {id: 'account-a'}}),
    request: async (url, options = {}) => {
      calls.push({url, ...options});
      if (url.endsWith('/resolve')) return scanResult;
      if (url.endsWith('/games')) return {items: []};
      if (url.includes('/products?')) return {items: rows, has_more: false};
      return {};
    },
    afterSave: async () => {}, viewInventory: () => {}});
  return {w, scanner, calls, finish: () => { scanner.destroy(); w.close(); }};
}

const pikachu = (number, read) => ({run: {id: 'run-1', decision: 'NEEDS_REVIEW', top_catalogue_id: 'card-1', risk_flags: [],
  ai_observation: {object_type: 'CARD', game: 'Pokemon', language: 'English', name_guess: 'Pikachu', card_number: read}},
  candidates: [{id: 'candidate-1', catalogue_id: 'card-1', rank: 1, score: 0.9, source_kind: 'CATALOGUE',
    image_url: 'https://example.test/p.png', candidate_snapshot: {name: 'Pikachu', game: 'Pokemon', set_name: 'Base Set',
      card_number: number, language: 'English', product_type: 'CARD'}}]});
const doubt = scanner => scanner.details.querySelector('.dr-scan-doubt')?.textContent || '';

(async () => {
  // (4) "58" in the catalogue is the card read as "58/102": no number warning.
  {
    const f = fixture(pikachu('58', '58/102'));
    await f.scanner.recognise('data:image/jpeg;base64,AA==');
    f.scanner.openDetails(f.scanner.items[0]); await settle();
    assert.doesNotMatch(doubt(f.scanner), /not the number read/);
    f.finish(); checks++;
  }
  // A real difference still warns: "58" against a read of "59/102", and a full "58/102" against "58/130".
  for (const [own, read] of [['58', '59/102'], ['58/102', '58/130'], ['BT18-018', 'BT13-018']]) {
    const f = fixture(pikachu(own, read));
    await f.scanner.recognise('data:image/jpeg;base64,AA==');
    f.scanner.openDetails(f.scanner.items[0]); await settle();
    assert.match(doubt(f.scanner), /not the number read/, `${own} vs ${read}`);
    f.finish(); checks++;
  }
  // (6) A touch that starts as the results are redrawn is ignored; the next tap chooses.
  {
    const rows = [{key: 'r:1', source_kind: 'REFERENCE', provider: 'Bandai Official', provider_id: 'M1-1',
      name: 'Mega Zygarde', card_number: '046/080', language: 'Japanese', system_code: 'POKEMON_TCG', product_type: 'CARD',
      image_url: 'https://example.test/z.png'}];
    const f = fixture(pikachu('58', '58/102'), rows);
    await f.scanner.recognise('data:image/jpeg;base64,AA==');
    f.scanner.openDetails(f.scanner.items[0]); f.scanner.openSearch(); await settle();
    const input = f.scanner.details.querySelector('input');
    input.value = 'Zygarde'; input.dispatchEvent(new f.w.KeyboardEvent('keydown', {key: 'Enter'})); await settle();
    const result = f.scanner.details.querySelector('.dr-scan-search-result');
    assert.ok(result, 'the search list is drawn');
    result.dispatchEvent(new f.w.Event('pointerdown', {bubbles: true}));   // right as the list was drawn
    result.click(); await settle();
    assert.notEqual(f.scanner.edit.searchSelected, true, 'a touch that began as the list changed is not a choice');
    f.scanner.edit.searchState.drawnAt = Date.now() - 1000;               // the list has been still
    result.dispatchEvent(new f.w.Event('pointerdown', {bubbles: true}));
    result.click(); await settle();
    assert.equal(f.scanner.edit.searchSelected, true, 'a deliberate tap chooses');
    assert.equal(f.scanner.edit.selected.reference_selection.provider_id, 'M1-1');
    f.finish(); checks++;
  }
  console.log(`Night video points (6 Dec): ${checks} number-warning and search-tap checks passed.`);
})().catch(error => { console.error(error); process.exit(1); });
