/* Package 24-G part 1: the scan result answers one question, "Is this your
   card?". The card, its identity in plain words, its value with source and
   date (or the plain reason there is none), Add to collection, and Not this
   card (the closest three, then search). No internal ids, scan modes or
   provider names. After Add the card is first in the collection and on Home.
   The real scanner and hub scripts run in jsdom; only the network is a fake. */
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const base = path.join(__dirname, '../../backend/app/static');
const source = fs.readFileSync(path.join(base, 'scanner-flow.js'), 'utf8');
const priceSource = fs.readFileSync(path.join(base, 'reference-value-display.js'), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));
async function settle() { for (let i = 0; i < 12; i++) await tick(); }
let checks = 0;

function fixture(request) {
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
    request: async (url, options = {}) => { calls.push({url, ...options}); return request(url, options); },
    afterSave: async () => { scanner.afterSaveCalls = (scanner.afterSaveCalls || 0) + 1; },
    viewInventory: () => {}});
  return {w, scanner, calls, finish: () => { scanner.destroy(); w.close(); }};
}

const card = (n, extra = {}) => ({id: `candidate-${n}`, catalogue_id: `card-${n}`, rank: n, score: 0.9 - n * 0.01,
  source_kind: 'CATALOGUE', market_value_minor: 1500 + n, market_value_source: 'TCGDEX_CARDMARKET',
  pricing_updated_at: '2026-12-03T04:30:00Z', image_url: `https://example.test/card-${n}.png`,
  candidate_snapshot: {name: `Card ${n}`, game: 'One Piece', set_name: 'Royal Blood', card_number: `OP10-04${n}`,
    language: 'English', variant: 'Standard art', product_type: 'CARD'}, ...extra});
const scan = (candidates, run = {}) => ({run: {id: 'run-1', decision: 'EXACT_CANDIDATE', top_catalogue_id: candidates[0]?.catalogue_id,
  ai_observation: {object_type: 'CARD', game: 'One Piece', language: 'English', name_guess: 'Kyros', card_number: 'OP10-046'}, ...run},
  candidates});
const text = f => f.scanner.details.textContent;
const buttons = f => [...f.scanner.details.querySelectorAll('button')];
const byText = (f, label) => buttons(f).find(b => b.textContent.trim() === label);

(async () => {
  // One question: the card, plain identity, value with source and date, Add and Not this card.
  {
    const f = fixture(async () => scan([card(1), card(2), card(3), card(4), card(5)]));
    await f.scanner.recognise('data:image/jpeg;base64,AA==');
    const item = f.scanner.items[0]; f.scanner.openDetails(item);
    assert.equal(f.scanner.details.querySelector('#dr-scan-details-title').textContent, 'Is this your card?');
    assert.equal(f.scanner.details.querySelector('.dr-scan-result-name').textContent, 'Card 1');
    assert.equal(f.scanner.details.querySelector('.dr-scan-result-identity').textContent, 'Royal Blood · No. OP10-041 · Standard art');
    assert.equal(f.scanner.details.querySelector('.dr-scan-result-value').textContent, '£15.01 · 3 Dec 2026');
    const add = f.scanner.details.querySelector('[data-details-save]');
    assert.equal(add.textContent, 'Add to collection'); assert.equal(add.disabled, false);
    assert.ok(add.classList.contains('dr-scan-primary'), 'Add is the primary button');
    // The other suggestions wait behind "Not this card".
    assert.equal(f.scanner.details.querySelector('.dr-scan-choices').hidden, true);
    f.scanner.details.querySelector('[data-not-this-card]').click();
    assert.equal(f.scanner.details.querySelector('.dr-scan-choices').hidden, false);
    assert.equal(f.scanner.details.querySelectorAll('.dr-scan-alternative').length, 3, 'the closest three');
    assert.ok(byText(f, 'Search for it') || f.scanner.details.querySelector('.dr-scan-search-tile'), 'then search');
    // No internal ids, scan modes or provider codes anywhere on the sheet.
    assert.doesNotMatch(text(f), /\bRAW\b|candidate-|card-\d|CATALOGUE|TCGDEX|CardSight|EXACT_CANDIDATE|run-1/);
    f.finish(); checks++;
  }
  // A suggestion from the outside service is labelled as a suggestion, never by its name.
  {
    const f = fixture(async () => ({...scan([card(1)]), assist_suggestion: {candidate_id: 'candidate-1', label: 'Suggested by CardSight', auto_confirmed: false}}));
    await f.scanner.recognise('data:image/jpeg;base64,AA==');
    f.scanner.openDetails(f.scanner.items[0]);
    f.scanner.details.querySelector('[data-not-this-card]')?.click();
    assert.doesNotMatch(text(f), /CardSight/);
    f.finish(); checks++;
  }
  // No value: the plain reason, and the card can still be added.
  {
    const f = fixture(async () => scan([card(1, {market_value_minor: null, market_value_source: null, pricing_updated_at: null})]));
    await f.scanner.recognise('data:image/jpeg;base64,AA==');
    f.scanner.openDetails(f.scanner.items[0]);
    assert.equal(f.scanner.details.querySelector('.dr-scan-result-value').textContent, 'No value yet for this exact card');
    assert.equal(f.scanner.details.querySelector('[data-details-save]').disabled, false);
    f.finish(); checks++;
  }
  // Owner decision 19 Dec 2026: no value but a Drop Rate estimate: the bare figure and its date,
  // never "estimate"; it is not counted as a value (scan totals and the Sell prefill read valueOf).
  {
    const figure = {is_estimate: true, price_kind: 'DROP_RATE_ESTIMATE', use: 'DISPLAY_ONLY_NOT_A_MARKET_PRICE', currency: 'GBP',
      label: 'Drop Rate estimate · from cards of the same set and rarity', estimate_minor: 42, low_minor: 30, high_minor: 55,
      method: 'COHORT_MEDIAN', evidence_class: 'SET_RARITY_PEERS', confidence: 'MEDIUM', sample_size: 6,
      computed_at: '2026-12-18T07:00:00Z'};
    const f = fixture(async () => scan([card(1, {market_value_minor: null, market_value_source: null, pricing_updated_at: null,
      value_note: 'No price yet for this exact printing. A different printing or language is never used instead.',
      drop_rate_estimate: figure})]));
    await f.scanner.recognise('data:image/jpeg;base64,AA==');
    f.scanner.openDetails(f.scanner.items[0]);
    assert.equal(f.scanner.details.querySelector('.dr-scan-result-value').textContent, '£0.42 · 18 Dec 2026');
    assert.doesNotMatch(text(f), /[Ee]stimate|Drop Rate (?:price|estimate)|No value yet|No price yet|confidence/);
    assert.equal(f.scanner.details.querySelector('[data-details-save]').disabled, false);
    f.finish(); checks++;
    // An observed value always wins; a payload that is not display-only shows nothing.
    const g = fixture(async () => scan([card(1, {drop_rate_estimate: figure})]));
    await g.scanner.recognise('data:image/jpeg;base64,AA==');
    g.scanner.openDetails(g.scanner.items[0]);
    assert.equal(g.scanner.details.querySelector('.dr-scan-result-value').textContent, '£15.01 · 3 Dec 2026');
    g.finish(); checks++;
    const h = fixture(async () => scan([card(1, {market_value_minor: null, market_value_source: null, pricing_updated_at: null,
      drop_rate_estimate: {...figure, use: 'MARKET_VALUE'}})]));
    await h.scanner.recognise('data:image/jpeg;base64,AA==');
    h.scanner.openDetails(h.scanner.items[0]);
    assert.equal(h.scanner.details.querySelector('.dr-scan-result-value').textContent, 'No value yet for this exact card');
    h.finish(); checks++;
  }
  // Owner test 4 Dec: every scan needed review, so the tile said only "Check
  // match". A suggestion still to be checked shows its value on the tile and
  // in the result, all-language Cardmarket guides labelled as such (A1).
  {
    const f = fixture(async () => scan([card(1, {market_value_minor: 35, market_value_source: 'CARDMARKET_ESTIMATE',
      pricing_updated_at: '2026-12-02T01:41:04Z'})], {decision: 'NEEDS_REVIEW',
      ai_observation: {object_type: 'CARD', game: 'One Piece', language: 'English', name_guess: 'Card 1', card_number: 'OP10-041'}}));
    await f.scanner.recognise('data:image/jpeg;base64,AA==');
    const item = f.scanner.items[0];
    assert.equal(item.status, 'unresolved'); assert.equal(item.selected, null);
    f.scanner.render();
    assert.match(f.scanner.dialog.querySelector('.dr-scan-tile').textContent, /OP10-041£0\.35 · Check match/);
    assert.match(f.scanner.dialog.querySelector('.dr-scan-total').textContent, /^(?!.*£0\.35)/, 'not totalled until chosen');
    f.scanner.openDetails(item);
    assert.equal(f.scanner.details.querySelector('.dr-scan-result-value').textContent, '£0.35 · 2 Dec 2026');
    f.finish(); checks++;
  }
  // Video review 4 Dec: a suggestion whose name differs from the name read on the
  // card shows no confident price until it is confirmed.
  {
    const f = fixture(async () => scan([card(1, {market_value_minor: 35, market_value_source: 'CARDMARKET_ESTIMATE'})],
      {decision: 'NEEDS_REVIEW'}));
    await f.scanner.recognise('data:image/jpeg;base64,AA==');
    f.scanner.render();
    const tile = f.scanner.dialog.querySelector('.dr-scan-tile').textContent;
    assert.doesNotMatch(tile, /£0\.35/); assert.match(tile, /Check match/);
    f.finish(); checks++;
  }
  // Video review 4 Dec: the review footer agrees with its rows. Money only for
  // confirmed cards; scans still to check are counted apart, never as "without
  // a market value".
  {
    const f = fixture(async () => scan([card(1, {market_value_minor: 35, market_value_source: 'CARDMARKET_ESTIMATE'})],
      {decision: 'NEEDS_REVIEW'}));
    await f.scanner.recognise('data:image/jpeg;base64,AA==');
    await f.scanner.recognise('data:image/jpeg;base64,AA==');
    const totals = f.scanner.totals();
    assert.deepEqual([totals.value, totals.toCheck, totals.toCheckValued, totals.unknown], [null, 2, 2, 0]);
    f.scanner.showReview();
    assert.equal(f.scanner.find('.dr-scan-review-total').textContent, 'No confirmed value yet');
    const count = f.scanner.find('.dr-scan-review-count').textContent;
    assert.match(count, /2 to review/); assert.match(count, /2 to check show a value/);
    assert.doesNotMatch(count, /without a market value/);
    f.finish(); checks++;
  }
  // No value: the server's plain reason for this suggestion, said once.
  {
    const note = 'No current price: the last price for this printing is from 29 Oct 2026, more than 7 days ago.';
    const f = fixture(async () => scan([card(1, {market_value_minor: null, market_value_source: null, pricing_updated_at: null,
      value_note: note})], {decision: 'NEEDS_REVIEW'}));
    await f.scanner.recognise('data:image/jpeg;base64,AA==');
    f.scanner.render();
    assert.equal(f.scanner.dialog.querySelector('.dr-scan-tile').textContent.includes('Check match'), true);
    f.scanner.openDetails(f.scanner.items[0]);
    assert.equal(f.scanner.details.querySelector('.dr-scan-result-value').textContent, note);
    assert.equal(text(f).split(note).length - 1, 1, 'the reason is said once');
    f.finish(); checks++;
  }
  // No suggestions at all: said plainly, and Search opens with what the scan read.
  {
    const f = fixture(async () => scan([], {decision: 'NO_MATCH', top_catalogue_id: null}));
    await f.scanner.recognise('data:image/jpeg;base64,AA==');
    const item = f.scanner.items[0]; f.scanner.openDetails(item);
    assert.match(text(f), /We couldn't recognise this card\. Search for it/);
    assert.doesNotMatch(text(f), /does not match|scan type|\bRAW\b/);
    assert.equal(f.scanner.details.querySelector('.dr-scan-choices').hidden, false, 'search is in view at once');
    f.scanner.details.querySelector('[data-scan-search]').click();
    assert.equal(f.scanner.details.querySelector('.dr-scan-search-input').value, 'Kyros OP10-046');
    f.finish(); checks++;
  }
  // Rows the engine read and then ruled out are not "a mismatch with RAW" either.
  {
    const f = fixture(async () => scan([card(1, {hard_rejected: true})], {decision: 'NEEDS_REVIEW', top_catalogue_id: null}));
    await f.scanner.recognise('data:image/jpeg;base64,AA==');
    assert.equal(f.scanner.items[0].error, "We couldn't recognise this card. Search for it");
    f.finish(); checks++;
  }
  // Picking another card from "Not this card" makes it the answer shown, value and all.
  {
    const f = fixture(async () => scan([card(1), card(2), card(3)]));
    await f.scanner.recognise('data:image/jpeg;base64,AA==');
    f.scanner.openDetails(f.scanner.items[0]);
    f.scanner.details.querySelector('[data-not-this-card]').click();
    f.scanner.details.querySelectorAll('.dr-scan-alternative')[1].click(); await settle();
    assert.equal(f.scanner.details.querySelector('.dr-scan-result-name').textContent, 'Card 2');
    assert.match(f.scanner.details.querySelector('.dr-scan-result-value').textContent, /^£15\.02/);
    f.finish(); checks++;
  }

  // After Add: the collection shows newest first with no filters, and Home's
  // "Recently added" is its own newest-first read (it said "No cards yet" beside a full collection).
  {
    const html = fs.readFileSync(path.join(base, 'owner.html'), 'utf8').replace(/<script[^>]*><\/script>/g, '');
    const dom = new JSDOM(html, {url: 'https://example.test/owner', runScripts: 'outside-only', pretendToBeVisual: true});
    const w = dom.window, ctx = dom.getInternalVMContext(), run = code => vm.runInContext(code, ctx);
    w.scrollTo = () => {};
    const calls = [];
    const newest = {id: 'new-copy', name: 'Kyros, Royal Blood', catalogue_id: 'card-1', status: 'APPROVED',
      created_at: '2026-12-04T10:00:00Z', market_value_minor: 1501, copy_count: 1};
    const older = {id: 'old-copy', name: 'Valuable older card', catalogue_id: 'card-9', status: 'APPROVED',
      created_at: '2026-11-01T10:00:00Z', market_value_minor: 99000, copy_count: 1};
    w.fetch = async url => {
      const u = new URL(String(url), 'https://example.test'); calls.push(u);
      const answers = {
        '/api/v1/access/me': {access: {access_role: 'OWNER', portal: 'OWNER_PORTAL', display_name: 'Seller'}},
        '/api/v1/owner/overview': {summary: {total_inventory_count: 25}},
        '/api/v1/owner/insights': {top_valued: [], weekly_movers: []},
        '/api/v1/owner/channels': {channels: [], items: [], total: 0},
        '/api/v1/owner/inventory': u.searchParams.get('sort') === 'newest'
          ? {items: [newest, older], total: 25, copy_total: 25}
          : {items: [older, newest], total: 25, copy_total: 25},
      };
      if (!(u.pathname in answers)) throw new Error('Unexpected request ' + u.pathname);
      return {ok: true, status: 200, headers: {get: () => null}, json: async () => JSON.parse(JSON.stringify(answers[u.pathname]))};
    };
    const scripts = [...fs.readFileSync(path.join(base, 'owner.html'), 'utf8').matchAll(/<script src="\/assets\/([^"?]+)/g)].map(m => m[1]);
    for (const name of scripts.slice(0, scripts.indexOf('owner-portal.js') + 1)) {
      let code = fs.readFileSync(path.join(base, name), 'utf8');
      if (name === 'owner-portal.js') code = code.replace(/\ninitialise\(\);\s*$/, '\n').replaceAll('window.location.replace(', 'window.testNavigate(');
      run(code);
    }
    w.testNavigate = () => {};
    run(`saveSession({access_token:'access-a',refresh_token:'refresh-a',user:{id:'a',email:'a@example.test'}});`);
    await run('openOwnerPortal()'); await settle();
    // Home: the collection opens sorted by value, yet "Recently added" lists the newest copy first.
    assert.equal(run('state.inventory.sort'), 'value_desc');
    const home = w.document.getElementById('owner-overview-latest');
    assert.doesNotMatch(home.textContent, /No cards yet|No inventory yet/);
    assert.match(home.querySelector('.owner-latest-card').textContent, /Kyros, Royal Blood/);
    // A filtered, value-sorted collection, then an Add from the scanner.
    run(`state.inventory.game='POKEMON_TCG';state.inventory.offset=40;`);
    calls.length = 0;
    await run('window.DropRateCollection.showNewestAfterAdd()'); await settle();
    assert.equal(run('state.inventory.sort'), 'newest');
    assert.equal(run('state.inventory.game'), '', 'filters that could hide the new card are cleared');
    assert.equal(run('state.inventory.offset'), 0);
    const reads = calls.filter(u => u.pathname === '/api/v1/owner/inventory');
    assert.equal(reads.length, 2, 'the collection and Home both read again');
    assert.ok(reads.every(u => u.searchParams.get('sort') === 'newest' && !u.searchParams.get('game')));
    const firstTile = w.document.querySelector('#owner-inventory-grid article, #owner-inventory-grid .owner-inventory-card');
    assert.ok(firstTile && /Kyros, Royal Blood/.test(firstTile.textContent), 'the card just added is first in the collection');
    assert.match(home.querySelector('.owner-latest-card').textContent, /Kyros, Royal Blood/);
    w.close(); checks++;
  }
  // The hub's scanner hands its Add to that newest-first view.
  {
    const recognition = fs.readFileSync(path.join(base, 'owner-scan-launch.js'), 'utf8');
    assert.match(recognition, /afterSave: \(\) => Promise\.all\(\[loadOwnerOverview\(\),\s*window\.DropRateCollection\?\.showNewestAfterAdd/);
    checks++;
  }
  console.log(`Scan result and add (24-G part 1): ${checks} one-question, plain-words, no-suggestion, choice and newest-first scenarios passed.`);
})().catch(error => { console.error(error); process.exit(1); });
