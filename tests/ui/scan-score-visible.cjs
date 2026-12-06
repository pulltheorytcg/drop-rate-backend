/* Phone test 6 Dec 2026, owner: "make sure it allows me to select right or wrong on the card
   scans, I couldn't see that previously". Right / Wrong was only in the review list; a seller
   who opens results from the tile never saw it. It is now at the top of the "Is this your card?"
   sheet and of each review row, also after Add, and each tap is kept on the scan (/score).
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

function fixture(scanResult) {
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
      if (url.endsWith('/feedback')) return {};
      if (url.endsWith('/score')) return {kept: true};
      if (url.endsWith('/owner/recognition-intake')) return {inventory: {id: 'inv-1', inventory_code: 'INV-1', version: 1}};
      return {};
    },
    afterSave: async () => {}, viewInventory: () => {}});
  const taps = () => calls.filter(call => call.url.endsWith('/score')).map(call => JSON.parse(call.body).tap);
  const feedback = () => calls.filter(call => call.url.endsWith('/feedback')).map(call => JSON.parse(call.body));
  return {w, scanner, calls, taps, feedback, finish: () => { scanner.destroy(); w.close(); }};
}

const card = (n, extra = {}) => ({id: `candidate-${n}`, catalogue_id: `card-${n}`, rank: n, score: 0.95 - n * 0.1,
  source_kind: 'CATALOGUE', image_url: `https://example.test/card-${n}.png`,
  candidate_snapshot: {name: n === 1 ? 'Shanks' : 'Kuzan', game: 'One Piece', set_name: 'Wings of the Captain',
    card_number: n === 1 ? 'OP06-007' : 'OP02-121', language: 'English', variant: 'Foil', product_type: 'CARD'}, ...extra});
const scan = (run = {}) => ({run: {id: 'run-1', decision: 'NEEDS_REVIEW', top_catalogue_id: 'card-1', risk_flags: [],
  ai_observation: {object_type: 'CARD', game: 'One Piece', language: 'English', name_guess: 'Shanks', card_number: 'OP06-007'}, ...run},
  candidates: [card(1), card(2)]});
const sheetScore = scanner => scanner.details.querySelector(':scope > .dr-scan-score');

(async () => {
  // The path the owner used: the result tile opens "Is this your card?"; Right / Wrong is first in it.
  {
    const f = fixture(scan());
    await f.scanner.recognise('data:image/jpeg;base64,AA==');
    f.scanner.render();
    f.scanner.find('.dr-scan-tile').click(); await settle();
    const row = sheetScore(f.scanner);
    assert.ok(row, 'the sheet a tile opens shows Right / Wrong');
    const children = [...f.scanner.details.children];
    assert.ok(children.indexOf(row) < children.indexOf(f.scanner.details.querySelector('.dr-scan-details-content')),
      'above the pictures, so it is on screen without scrolling');
    assert.match(row.textContent, /Was the first suggestion right\?/);
    row.querySelector('[data-score="wrong"]').click(); await settle();
    assert.deepEqual(f.taps(), ['WRONG'], 'the tap is kept on the scan');
    assert.equal(f.feedback().length, 0, 'Wrong is not an answer by itself');
    assert.equal(f.scanner.details.querySelector('.dr-scan-choices').hidden, false, 'Wrong shows the other choices at once');
    assert.equal(sheetScore(f.scanner).querySelector('[data-score="wrong"]').getAttribute('aria-pressed'), 'true');
    f.finish(); checks++;
  }
  // Right in the sheet: kept as a tap, and our first suggestion is saved as the answer (no Add).
  {
    const f = fixture(scan());
    await f.scanner.recognise('data:image/jpeg;base64,AA==');
    f.scanner.openDetails(f.scanner.items[0]); await settle();
    sheetScore(f.scanner).querySelector('[data-score="right"]').click(); await settle();
    assert.deepEqual(f.taps(), ['RIGHT']);
    assert.deepEqual(f.feedback().map(row => [row.outcome, row.selected_catalogue_id]), [['CONFIRMED_TOP', 'card-1']]);
    assert.equal(f.calls.filter(call => call.url.endsWith('/owner/recognition-intake')).length, 0, 'scoring never adds');
    assert.match(sheetScore(f.scanner).textContent, /Scored: right · saved/);
    f.finish(); checks++;
  }
  // The review list: the row sits under the heading, before the picture and the photo choice,
  // and stays after the answer is saved (it used to vanish).
  {
    const f = fixture(scan());
    await f.scanner.recognise('data:image/jpeg;base64,AA==');
    f.scanner.showReview(); await settle();
    const item = f.scanner.dialog.querySelector('.dr-scan-review-item');
    const score = item.querySelector(':scope > .dr-scan-score');
    assert.ok(score, 'score row on the review row itself');
    assert.ok([...item.children].indexOf(score) < [...item.children].indexOf(item.querySelector('.dr-scan-review-body')));
    score.querySelector('[data-score="right"]').click(); await settle();
    const again = f.scanner.dialog.querySelector('.dr-scan-review-item > .dr-scan-score');
    assert.ok(again, 'still shown once the answer is saved');
    assert.equal(again.querySelector('[data-score="right"]').getAttribute('aria-pressed'), 'true');
    f.finish(); checks++;
  }
  // After Add: still scoreable; Right is off when another card than our first suggestion was added.
  {
    const f = fixture(scan());
    await f.scanner.recognise('data:image/jpeg;base64,AA==');
    const item = f.scanner.items[0];
    item.status = 'added'; item.selected = item.suggested;
    f.scanner.showReview(); await settle();
    let score = f.scanner.dialog.querySelector('.dr-scan-review-item > .dr-scan-score');
    assert.ok(score, 'shown after Add');
    score.querySelector('[data-score="right"]').click(); await settle();
    assert.deepEqual(f.taps(), ['RIGHT']);
    assert.equal(f.feedback().length, 0, 'the saved answer is left as it is');
    item.selected = item.candidates[1]; item.score = null; f.scanner.render(); await settle();
    score = f.scanner.dialog.querySelector('.dr-scan-review-item > .dr-scan-score');
    assert.equal(score.querySelector('[data-score="right"]').disabled, true, 'another card was added: not "right"');
    score.querySelector('[data-score="wrong"]').click(); await settle();
    assert.deepEqual(f.taps(), ['RIGHT', 'WRONG']);
    f.finish(); checks++;
  }
  // A failed save says so and can be tapped again.
  {
    const f = fixture(scan());
    const request = f.scanner.options.request;
    f.scanner.options.request = async (url, options) => url.endsWith('/score') ? Promise.reject(new Error('offline')) : request(url, options);
    await f.scanner.recognise('data:image/jpeg;base64,AA==');
    f.scanner.showReview(); await settle();
    f.scanner.dialog.querySelector('.dr-scan-review-item > .dr-scan-score [data-score="wrong"]').click(); await settle();
    assert.match(f.scanner.dialog.querySelector('.dr-scan-review-item > .dr-scan-score').textContent, /Score not saved · tap again/);
    f.finish(); checks++;
  }
  console.log(`Scan score visible (phone test 6 Dec): ${checks} sheet, review, after-Add and failure scenarios passed.`);
})().catch(error => { console.error(error); process.exit(1); });
