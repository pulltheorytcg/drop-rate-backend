/* Live scan 11 Dec 2026 (Kyros OP10-046, read "OP10-045"): a one-character misread of the chosen card's number, which
   the engine itself settled from the card's listing (a provider-override number signal), is not a doubt. The card's own
   number shows; the raw read sits under a small "Details" fold. Anything else is as before. The real scanner runs in
   jsdom; only the network is a fake. */
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const base = path.join(__dirname, '../../backend/app/static');
const source = fs.readFileSync(path.join(base, 'scanner-flow.js'), 'utf8');
const priceSource = fs.readFileSync(path.join(base, 'reference-value-display.js'), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));
async function settle() { for (let i = 0; i < 20; i++) await tick(); await new Promise(r => setTimeout(r, 5)); for (let i = 0; i < 20; i++) await tick(); }
let checks = 0;

const override = (observed, recovered) => ({card_number: {match: 1, source: 'provider_override', observed, candidate: recovered,
  recovered, confidence: 0.99, ocr_conflict: true}});
const kyros = (signals) => ({id: 'candidate-1', catalogue_id: 'card-1', rank: 1, score: 0.9, source_kind: 'CATALOGUE',
  market_value_minor: 120, market_value_source: 'CARDMARKET_ESTIMATE', pricing_updated_at: '2026-12-11T01:00:00Z',
  image_url: 'https://example.test/kyros.png', signals,
  candidate_snapshot: {name: 'Kyros', game: 'One Piece', set_name: 'Royal Blood', card_number: 'OP10-046', language: 'English',
    variant: 'Base', product_type: 'CARD'}});
const scan = (read, signals, rated) => ({run: {id: 'run-1', decision: 'NEEDS_REVIEW', top_catalogue_id: 'card-1', risk_flags: [],
  ai_observation: {object_type: 'CARD', game: 'One Piece', language: 'English', name_guess: 'Kyros', card_number: read,
    ...(rated === undefined ? {} : {card_number_confidence: rated})}},
  candidates: [kyros(signals)]});

function fixture(result) {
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
    request: async url => url.endsWith('/resolve') ? result : {}, afterSave: async () => {}, viewInventory: () => {}});
  return {w, scanner, finish: () => { scanner.destroy(); w.close(); }};
}

async function look(result) {
  const f = fixture(result);
  await f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
  f.scanner.showReview(); await settle();
  const row = f.scanner.dialog.querySelector('.dr-scan-review-item');
  const review = {plainNote: [...row.querySelectorAll(':scope > .dr-scan-result-read')].map(n => n.textContent),
                  fold: row.querySelector('.dr-scan-read-details')?.textContent || null};
  f.scanner.openDetails(f.scanner.items[0]); await settle();
  const sheet = f.scanner.details.textContent;
  f.finish();
  return {...review, sheet};
}

(async () => {
  // The live case: one character apart, settled by the listing. No doubt; the read only in the fold.
  {
    const got = await look(scan('OP10-045', override('OP10-045', 'OP10-046')));
    assert.deepEqual(got.plainNote, [], 'no "Read from your card" line on the tile');
    assert.match(got.fold, /Details/); assert.match(got.fold, /Read from your card: OP10-045 · matched to OP10-046/);
    assert.doesNotMatch(got.sheet, /is not the number read/, 'no doubt line');
    assert.match(got.sheet, /No\. OP10-046/, 'the card\'s own number shows');
    checks++;
  }
  // Not settled by the listing: as before (the note and the doubt).
  {
    const got = await look(scan('OP10-045', {}));
    assert.deepEqual(got.plainNote, ['Read from your card: OP10-045']);
    assert.equal(got.fold, null);
    assert.match(got.sheet, /its number \(OP10-046\) is not the number read from your card \(OP10-045\)/);
    checks++;
  }
  // Two characters apart, even with the override: as before.
  {
    const got = await look(scan('OP10-015', override('OP10-015', 'OP10-046')));
    assert.deepEqual(got.plainNote, ['Read from your card: OP10-015']);
    assert.match(got.sheet, /is not the number read/);
    checks++;
  }
  // The override recovered another number than the card's: as before.
  {
    const got = await look(scan('OP10-045', override('OP10-045', 'OP10-047')));
    assert.deepEqual(got.plainNote, ['Read from your card: OP10-045']);
    checks++;
  }
  // The read is the card's number: nothing at all, as before.
  {
    const got = await look(scan('OP10-046', override('OP10-046', 'OP10-046')));
    assert.deepEqual(got.plainNote, []); assert.equal(got.fold, null);
    checks++;
  }
  /* 20 Dec 2026 (owner's test scans: Uta OP13-023 read "OP06-023" at 0.55): a number the reader itself rated a
     guess, settled by the listing, is not stated as what the card says. The seller is asked to check the number
     (still a doubt), and the raw read is only in the fold. */
  {
    const got = await look(scan('OP06-015', override('OP06-015', 'OP10-046'), 0.55));
    assert.deepEqual(got.plainNote, [], 'no "Read from your card" line on the tile');
    assert.match(got.fold, /Unclear read from your card: OP06-015 · matched to OP10-046 by its listing/);
    assert.doesNotMatch(got.sheet, /is not the number read/);
    assert.match(got.sheet, /the number on your card was hard to read, so check it says OP10-046/, 'still a doubt');
    checks++;
  }
  // Rated 0.60 or more, or not rated at all (0 is a rating; missing is not): as before.
  for (const rated of [0.6, 0.9, undefined, null, '0.2']) {
    const got = await look(scan('OP06-015', override('OP06-015', 'OP10-046'), rated));
    assert.deepEqual(got.plainNote, ['Read from your card: OP06-015'], String(rated));
    assert.match(got.sheet, /its number \(OP10-046\) is not the number read from your card \(OP06-015\)/);
    assert.doesNotMatch(got.sheet, /hard to read/);
    checks++;
  }
  // The recording's case (Trafalgar Law OP12-106, read "OP12-107" at 0.48, a library card the listing did not
  // settle): the same check prompt, and the fold does not claim the listing matched it.
  for (const signals of [{}, {card_number: {match: 0, source: 'provider', candidate: 'OP10-046'}}, override('OP06-015', 'OP10-047')]) {
    const got = await look(scan('OP10-047', signals, 0.48));
    assert.deepEqual(got.plainNote, []);
    assert.match(got.fold, /Unclear read from your card: OP10-047$/);
    assert.match(got.sheet, /the number on your card was hard to read, so check it says OP10-046/);
    assert.doesNotMatch(got.sheet, /is not the number read/);
    checks++;
  }
  // A guessed read one character off stays the 11 Dec rule (no doubt at all), not the new wording.
  {
    const got = await look(scan('OP10-045', override('OP10-045', 'OP10-046'), 0.4));
    assert.match(got.fold, /^Details ?Read from your card: OP10-045/);
    assert.doesNotMatch(got.sheet, /hard to read|is not the number read/);
    checks++;
  }
  console.log(`Scan read misread: ${checks} one-character, unsettled, two-character, other-number, same-number and guessed-read checks passed.`);
})().catch(error => { console.error(error); process.exit(1); });
