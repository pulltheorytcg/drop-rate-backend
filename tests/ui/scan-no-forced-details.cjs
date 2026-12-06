/* Owner test 4 Dec 2026, part B: "we shouldn't prompt users to review the
   card details and input those details, this should be automated; it should
   remain available if they choose, but we shouldn't force them".
   Details are filled from the scan (Near Mint for a raw card, language and
   finish from the matched printing). Add is one tap with an optional "Edit
   details". The seller is asked only where a wrong guess would put a
   different product in the collection: printings the engine cannot tell
   apart, as a one-tap choice. The real scanner runs in jsdom; only the
   network is a fake. */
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
      if (url.endsWith('/owner/recognition-intake')) return {inventory: {id: 'inv-1', inventory_code: 'INV-1', version: 1}};
      if (url.endsWith('/references/select')) return {catalogue_id: 'linked-printing', selected: {card_number: 'OP07-029'}};
      return {};
    },
    afterSave: async () => {}, viewInventory: () => {}});
  const saves = () => calls.filter(call => call.url.endsWith('/owner/recognition-intake')).map(call => JSON.parse(call.body));
  return {w, scanner, calls, saves, finish: () => { scanner.destroy(); w.close(); }};
}

const card = (n, extra = {}) => ({id: `candidate-${n}`, catalogue_id: `card-${n}`, rank: n, score: 0.95 - n * 0.001,
  source_kind: 'CATALOGUE', market_value_minor: 30 + n, market_value_source: 'CARDMARKET_ESTIMATE',
  pricing_updated_at: '2026-12-02T01:41:04Z', image_url: `https://example.test/card-${n}.png`,
  candidate_snapshot: {name: 'Basil Hawkins', game: 'One Piece', set_name: '500 Years in the Future', card_number: 'OP07-029',
    language: 'English', variant: 'Foil', product_type: 'CARD'}, ...extra});
const scan = (candidates, run = {}) => ({run: {id: 'run-1', decision: 'NEEDS_REVIEW', top_catalogue_id: candidates[0]?.catalogue_id,
  risk_flags: [], ai_observation: {object_type: 'CARD', game: 'One Piece', language: 'English', name_guess: 'Basil Hawkins',
    card_number: 'OP07-029'}, ...run}, candidates});

(async () => {
  // A suggestion to check: one tap adds it, filled from the scan; no sheet.
  {
    const f = fixture(scan([card(1), card(2, {catalogue_id: 'card-2', candidate_snapshot: {name: 'Sanji', card_number: 'OP07-064',
      game: 'One Piece', language: 'English', variant: 'Foil', product_type: 'CARD'}})]));
    await f.scanner.recognise('data:image/jpeg;base64,AA==');
    const item = f.scanner.items[0];
    assert.equal(item.status, 'unresolved');
    f.scanner.showReview();
    const add = f.scanner.dialog.querySelector('[data-quick-add]');
    assert.ok(add, 'one-tap Add on the review row'); assert.equal(add.textContent, 'Add');
    assert.ok(f.scanner.dialog.querySelector('[data-edit-details]'), 'Edit details stays available');
    assert.equal(f.scanner.dialog.querySelector('[data-quick-choice]'), null, 'no question when nothing is tied');
    add.click(); await settle();
    assert.equal(item.status, 'added');
    assert.equal(f.scanner.sheet.hidden, true, 'the details sheet never opened');
    const [saved] = f.saves();
    assert.equal(saved.selected_catalogue_id, 'card-1');
    assert.equal(saved.condition, 'Near Mint', 'raw card: Near Mint');
    assert.equal(saved.language, 'English', 'language from the matched printing');
    const feedback = f.calls.find(call => call.url.endsWith('/feedback'));
    assert.ok(feedback, 'the seller\'s tap is recorded as their answer');
    f.finish(); checks++;
  }
  // A catalogue printing without a language takes the language read from the card.
  {
    const f = fixture(scan([card(1, {candidate_snapshot: {name: 'Rebecca', card_number: 'OP05-091', game: 'One Piece',
      language: null, variant: 'Foil', product_type: 'CARD'}})], {ai_observation: {object_type: 'CARD', game: 'One Piece',
      language: 'Japanese', name_guess: 'Rebecca', card_number: 'OP05-091'}}));
    await f.scanner.recognise('data:image/jpeg;base64,AA==');
    f.scanner.showReview(); f.scanner.dialog.querySelector('[data-quick-add]').click(); await settle();
    assert.equal(f.saves()[0].language, 'Japanese');
    f.finish(); checks++;
  }
  // Printings the engine cannot tell apart: one tap on the right one adds it.
  {
    const parallel = card(2, {catalogue_id: 'card-2-parallel', score: 0.949, candidate_snapshot: {name: 'Basil Hawkins (Parallel)',
      game: 'One Piece', set_name: '500 Years in the Future', card_number: 'OP07-029', language: 'English', variant: 'Parallel', product_type: 'CARD'}});
    const f = fixture(scan([card(1), parallel], {risk_flags: ['AMBIGUOUS_PRINTING']}));
    await f.scanner.recognise('data:image/jpeg;base64,AA==');
    f.scanner.showReview();
    assert.equal(f.scanner.dialog.querySelector('[data-quick-add]'), null, 'no blind Add when two printings tie');
    const choices = [...f.scanner.dialog.querySelectorAll('[data-quick-choice]')];
    assert.equal(choices.length, 2);
    assert.match(f.scanner.dialog.textContent, /Which printing is it\?/);
    choices[1].click(); await settle();
    assert.equal(f.saves()[0].selected_catalogue_id, 'card-2-parallel', 'the printing the seller tapped, never the other');
    f.finish(); checks++;
  }
  // A card-library printing is linked first, then added, still one tap.
  {
    const reference = {provider: 'Punk Records', system_code: 'ONE_PIECE_CARD_GAME', language: 'English', provider_id: 'OP07-029'};
    const f = fixture(scan([card(1, {catalogue_id: null, source_kind: 'PROVIDER', reference_selection: reference})], {top_catalogue_id: null}));
    await f.scanner.recognise('data:image/jpeg;base64,AA==');
    f.scanner.showReview(); f.scanner.dialog.querySelector('[data-quick-add]').click(); await settle();
    assert.deepEqual(JSON.parse(f.calls.find(call => call.url.endsWith('/references/select')).body), reference);
    assert.equal(f.saves()[0].selected_catalogue_id, 'linked-printing');
    f.finish(); checks++;
  }
  // Slabs keep their label checks: no one-tap Add.
  {
    const f = fixture(scan([card(1)]));
    f.scanner.mode = 'GRADED';
    await f.scanner.recognise('data:image/jpeg;base64,AA==');
    f.scanner.items[0].mode = 'GRADED';
    f.scanner.showReview();
    assert.equal(f.scanner.dialog.querySelector('[data-quick-add]'), null);
    f.finish(); checks++;
  }
  // The result sheet: Add is primary, the details are filled and folded away.
  {
    const f = fixture(scan([card(1)]));
    await f.scanner.recognise('data:image/jpeg;base64,AA==');
    f.scanner.openDetails(f.scanner.items[0]);
    const optional = f.scanner.details.querySelector('details.dr-scan-optional');
    assert.equal(optional.open, false);
    assert.equal(optional.querySelector('summary').textContent, 'Edit details · Near Mint · English · Foil · 1 copy');
    const save = f.scanner.details.querySelector('[data-details-save]');
    assert.equal(save.disabled, false, 'Add works without opening the details');
    f.finish(); checks++;
  }
  console.log(`Scan without forced details (owner test 4 Dec, part B): ${checks} one-tap, filled-in, tie and slab scenarios passed.`);
})().catch(error => { console.error(error); process.exit(1); });
