/* Video review 4 Dec 2026, item D: with 55 cards waiting, one comic scan
   turned the bulk review button into "Review book details". The book prompt
   is only for a list of books; with cards waiting and none ready, the button
   says to choose each card (each row has its own one-tap Add). The real
   scanner runs in jsdom; only the network is a fake. */
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const base = path.join(__dirname, '../../backend/app/static');
const source = fs.readFileSync(path.join(base, 'scanner-flow.js'), 'utf8');
const priceSource = fs.readFileSync(path.join(base, 'reference-value-display.js'), 'utf8');
let checks = 0;

function fixture() {
  const dom = new JSDOM('<button id="launch">Scan</button>', {url: 'https://example.test', runScripts: 'outside-only', pretendToBeVisual: true});
  const w = dom.window;
  w.HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  w.HTMLDialogElement.prototype.close = function () { this.open = false; };
  w.HTMLMediaElement.prototype.play = async () => {};
  w.URL.createObjectURL = () => 'blob:preview'; w.URL.revokeObjectURL = () => {};
  w.fetch = async () => ({ok: false});
  w.eval(priceSource); w.eval(source);
  const scanner = new w.DropRateScanner.Scanner({role: 'seller',
    session: () => ({access_token: 'test-token', user: {id: 'account-a'}}),
    request: async () => ({}), afterSave: async () => {}, viewInventory: () => {}});
  scanner.startCamera = async () => {};
  return {scanner, finish: () => { scanner.destroy(); w.close(); }};
}
const cardItem = n => ({id: 'card-item-' + n, mode: 'RAW', quantity: 1, condition: 'Near Mint', status: 'unresolved',
  selected: null, suggested: null, candidates: [], run: {id: 'run-' + n, decision: 'NEEDS_REVIEW'}});
const bookItem = () => ({id: 'book-item', mode: 'COMIC', quantity: 1, status: 'unresolved', selected: null, candidates: [],
  bookResult: {status: 'NO_MATCH', fields: {}}});
const save = f => f.scanner.find('[data-action="save"]');

(async () => {
  {
    const f = fixture();
    f.scanner.items.push(cardItem(1), cardItem(2), bookItem());
    f.scanner.showReview();
    assert.equal(save(f).textContent, 'Choose each card above', 'never "Review book details" while cards wait');
    assert.equal(save(f).disabled, true);
    f.finish(); checks++;
  }
  {
    const f = fixture();
    f.scanner.items.push(bookItem());
    f.scanner.showReview();
    assert.equal(save(f).textContent, 'Review book details', 'a list of books still offers the book review');
    assert.equal(save(f).disabled, false);
    f.finish(); checks++;
  }
  console.log(`Bulk review button (video review 4 Dec, item D): ${checks} scenarios passed.`);
})().catch(error => { console.error(error); process.exit(1); });
