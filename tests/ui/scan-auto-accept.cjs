/* Owner test 4 Dec 2026, part C: "we need to be able to auto confirm cards
   for them, this depends on our recognition system". A scan the server's
   strict rule accepts (auto_accept.apply; OFF unless switched on) is added
   without a tap, recorded as our own answer (auto_accepted), shown as
   "Added automatically · tap to change", and undone in one tap (the copy is
   withdrawn). Anything else stays one tap. The real scanner runs in jsdom;
   only the network is a fake. */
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

function fixture(scanResult, {role = 'seller', refuseFeedback = false} = {}) {
  const dom = new JSDOM('<button id="launch">Scan</button>', {url: 'https://example.test', runScripts: 'outside-only', pretendToBeVisual: true});
  const w = dom.window;
  w.HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  w.HTMLDialogElement.prototype.close = function () { this.open = false; };
  w.HTMLMediaElement.prototype.play = async () => {};
  w.URL.createObjectURL = () => 'blob:preview'; w.URL.revokeObjectURL = () => {};
  w.fetch = async () => ({ok: false});
  w.eval(priceSource); w.eval(source);
  const calls = [];
  const scanner = new w.DropRateScanner.Scanner({role,
    session: () => ({access_token: 'test-token', user: {id: 'account-a'}}),
    request: async (url, options = {}) => {
      calls.push({url, ...options});
      if (url.endsWith('/resolve')) return scanResult;
      if (url.endsWith('/feedback')) {
        if (refuseFeedback) throw Object.assign(new Error("This scan can't be added automatically. Choose the card yourself."), {status: 409});
        return {};
      }
      if (url.endsWith('/owner/recognition-intake') || url.endsWith('/inventory/intake')) return {inventory: {id: 'inv-1', inventory_code: 'INV-1', version: 3}};
      if (url.endsWith('/withdraw')) return {message: 'Copy withdrawn. Its history is retained.'};
      if (url.endsWith('/references/select')) return {catalogue_id: 'linked-printing', selected: {card_number: 'OP11-092'}};
      return {};
    },
    afterSave: async () => {}, viewInventory: () => {}});
  const of = suffix => calls.filter(call => call.url.endsWith(suffix));
  return {w, scanner, calls, of, finish: () => { scanner.destroy(); w.close(); }};
}

const card = (n, extra = {}) => ({id: `candidate-${n}`, catalogue_id: `card-${n}`, rank: n, score: 0.97 - n * 0.01,
  source_kind: 'CATALOGUE', market_value_minor: 35, market_value_source: 'CARDMARKET_ESTIMATE',
  pricing_updated_at: '2026-12-02T01:41:04Z', image_url: `https://example.test/card-${n}.png`,
  candidate_snapshot: {name: 'Helmeppo', game: 'One Piece', set_name: 'A Fist of Divine Speed', card_number: 'OP11-092',
    language: 'English', variant: 'Foil', product_type: 'CARD'}, ...extra});
const decision = (extra = {}) => ({enabled: true, apply: true, eligible: true, candidate_id: 'candidate-1', catalogue_id: 'card-1',
  value_minor: 35, blockers: [], ...extra});
const scan = (candidates, autoAccept, run = {}) => ({run: {id: 'run-1', decision: 'NEEDS_REVIEW', top_catalogue_id: 'card-1',
  risk_flags: [], ai_observation: {object_type: 'CARD', game: 'One Piece', language: 'English', name_guess: 'Helmeppo',
    card_number: 'OP11-092'}, ...run}, candidates, auto_accept: autoAccept});
const tileText = f => f.scanner.dialog.querySelector('.dr-scan-tile').textContent;

(async () => {
  // Accepted by the rule: added with no tap, recorded as our own answer.
  {
    const f = fixture(scan([card(1), card(2)], decision()));
    await f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    const item = f.scanner.items[0];
    assert.equal(item.status, 'added');
    const feedback = JSON.parse(f.of('/feedback')[0].body);
    assert.deepEqual([feedback.outcome, feedback.selected_catalogue_id, feedback.auto_accepted], ['CONFIRMED_TOP', 'card-1', true]);
    assert.equal(f.of('/owner/recognition-intake').length, 1);
    assert.match(tileText(f), /Added automatically · tap to change/);
    // One-tap undo: the copy is withdrawn with its version; the scan is to choose again.
    f.scanner.showReview();
    f.scanner.dialog.querySelector('[data-auto-undo]').click(); await settle();
    assert.deepEqual(JSON.parse(f.of('/inv-1/withdraw')[0].body), {version: 3});
    assert.equal(item.status, 'unresolved'); assert.equal(item.selected, null); assert.equal(item.autoAccept, null);
    assert.ok(f.scanner.dialog.querySelector('[data-quick-add]'), 'then one tap, as for any scan');
    f.finish(); checks++;
  }
  // A card-library printing: linked into the catalogue first, then added; the
  // answer is the search-style one a seller's own tap records, marked ours.
  {
    const reference = {provider: 'Punk Records', system_code: 'ONE_PIECE_CARD_GAME', language: 'English', provider_id: 'OP11-092'};
    const lib = card(1, {catalogue_id: null, source_kind: 'PROVIDER', reference_selection: reference});
    const f = fixture(scan([lib], decision({catalogue_id: null, library_printing: reference}), {top_catalogue_id: null}));
    await f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    assert.deepEqual(JSON.parse(f.of('/references/select')[0].body), reference);
    const feedback = JSON.parse(f.of('/feedback')[0].body);
    assert.deepEqual([feedback.outcome, feedback.selected_catalogue_id, feedback.auto_accepted], ['CORRECTED_BY_SEARCH', 'linked-printing', true]);
    assert.equal(f.scanner.items[0].status, 'added');
    f.finish(); checks++;
  }
  // A library suggestion the server did not name as a library printing is not added.
  {
    const lib = card(1, {catalogue_id: null, source_kind: 'PROVIDER'});
    const f = fixture(scan([lib], decision({catalogue_id: null}), {top_catalogue_id: null}));
    await f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    assert.equal(f.of('/references/select').length + f.of('/owner/recognition-intake').length, 0);
    f.finish(); checks++;
  }
  // "Tap to change" on the tile: undone, and the result opens to choose.
  {
    const f = fixture(scan([card(1), card(2)], decision()));
    await f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    f.scanner.dialog.querySelector('.dr-scan-tile').click(); await settle();
    assert.equal(f.of('/withdraw').length, 1);
    assert.equal(f.scanner.sheet.hidden, false, 'the result is open to choose the right card');
    f.finish(); checks++;
  }
  // Not accepted by the rule (or switched off): nothing is added.
  for (const auto of [decision({apply: false, eligible: false, blockers: ['PRINTING_TIE']}),
                      decision({enabled: false, apply: false}), undefined]) {
    const f = fixture(scan([card(1)], auto));
    await f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    assert.equal(f.scanner.items[0].status, 'unresolved');
    assert.equal(f.of('/owner/recognition-intake').length + f.of('/feedback').length, 0);
    f.finish(); checks++;
  }
  // Only our own first suggestion: a decision naming another card is ignored.
  {
    const f = fixture(scan([card(1), card(2)], decision({candidate_id: 'candidate-2', catalogue_id: 'card-2'})));
    await f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    assert.equal(f.of('/owner/recognition-intake').length, 0);
    f.finish(); checks++;
  }
  // The server's own check refuses: nothing is added and the scan is to choose.
  {
    const f = fixture(scan([card(1)], decision()), {refuseFeedback: true});
    await f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    const item = f.scanner.items[0];
    assert.equal(f.of('/owner/recognition-intake').length, 0);
    assert.equal(item.status, 'unresolved'); assert.equal(item.autoAccept, null); assert.equal(item.requests, null);
    f.finish(); checks++;
  }
  // Never for a founder's scanner, a slab or sealed product.
  {
    const f = fixture(scan([card(1)], decision()), {role: 'founder'});
    await f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    assert.equal(f.of('/inventory/intake').length, 0);
    f.finish(); checks++;
  }
  {
    const f = fixture(scan([card(1, {candidate_snapshot: {name: 'Booster Box', product_type: 'SEALED', game: 'One Piece'}})], decision()));
    await f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    assert.equal(f.of('/owner/recognition-intake').length, 0);
    f.finish(); checks++;
  }
  console.log(`Scan auto-accept (owner test 4 Dec, part C): ${checks} accepted, undo, refused, off and our-own-answer-only scenarios passed.`);
})().catch(error => { console.error(error); process.exit(1); });
