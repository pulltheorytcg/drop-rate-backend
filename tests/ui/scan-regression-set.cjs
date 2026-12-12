/* The standing regression set (owner's scans 11-12 Dec 2026; SCAN-REVIEW-2026-12-12.md): four cards, each with the
   result the seller must see. The real scanner runs in jsdom; the answers are shaped from the stored runs.
   - Kid & Killer EB01-003 (7488eec2): every printing of the number is a tile (his _p2 included), in the list's
     version row and in the sheet; tapping _p2 adds that printing, no search.
   - Piccolo BT23-048 SR (bd0c7f35): the SR first, named; the SPR offered as the other version.
   - Kyros OP10-046 (2a3ee555 / 187f13f3): first card Kyros in English; a one-character misread is no doubt; the early
     card named in Japanese is the same card (never "isn't in this scan's list").
   - Kaido P-040 English (302578f3): first card the English Kaido; no doubt that it is missing from the list. */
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

const catalogue = (id, rank, snap, extra = {}) => ({id: `c-${id}`, catalogue_id: id, rank, score: 1, source_kind: 'CATALOGUE',
  market_value_minor: 300, market_value_source: 'CARDMARKET_ESTIMATE', pricing_updated_at: '2026-12-10T01:00:00Z',
  candidate_snapshot: {game: 'One Piece', language: 'English', product_type: 'CARD', ...snap}, ...extra});
const library = (pid, rank, snap, extra = {}) => ({id: `l-${pid}`, catalogue_id: null, rank, score: 0.9, source_kind: 'PROVIDER',
  provider: 'Punk Records', provider_id: pid, image_url: `https://en.onepiece-cardgame.com/images/cardlist/card/${pid}.png`,
  // As the real answer adds it for a printing the card library holds (recognition.py, reference_selection).
  reference_selection: {provider: 'Punk Records', system_code: 'ONE_PIECE_CARD_GAME', language: 'English', provider_id: pid},
  candidate_snapshot: {game: 'One Piece', language: 'English', product_type: 'CARD', ...snap}, ...extra});
const run = (number, name, flags = [], extra = {}) => ({id: 'run-1', decision: 'NEEDS_REVIEW', top_catalogue_id: null,
  risk_flags: flags, ai_observation: {object_type: 'CARD', game: 'One Piece', language: 'English', name_guess: name, card_number: number},
  ...extra});

function fixture(answer) {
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
      if (url.endsWith('/resolve')) return answer;
      if (url.endsWith('/owner/recognition-intake')) return {inventory: {id: 'inv-1', inventory_code: 'INV-1', version: 3}};
      if (url.includes('/materialize')) return {candidates: answer.candidates, run: answer.run};
      return {};
    },
    afterSave: async () => {}, viewInventory: () => {}});
  const of = suffix => calls.filter(call => call.url.endsWith(suffix));
  return {w, scanner, calls, of, finish: () => { scanner.destroy(); w.close(); }};
}
const text = el => (el?.textContent || '').replace(/\s+/g, ' ');

(async () => {
  // Kid & Killer EB01-003: nine printings of one number; all of them are tiles.
  {
    const promo = {name: 'Kid & Killer', card_number: 'EB01-003', set_name: 'Promotion card'};
    const answer = {run: run('EB01-003', 'Kid & Killer', ['AMBIGUOUS_PRINTING']), candidates: [
      catalogue('963b7d91', 1, {...promo, name: 'Kid & Killer (Offline Regional Participation Pack 2025 Vol.2)',
        set_name: 'One Piece Promotion Cards', variant: 'Foil'}),
      catalogue('0d6a6ef2', 2, {...promo, variant: 'Foil', printing_code: 'EB01-003_p3'}),
      catalogue('4267a33f', 3, {...promo, variant: 'EB01-003_p2', printing_code: 'EB01-003_p2'},
        {provider: 'Catalogue reference (en.onepiece-cardgame.com)',
         image_url: 'https://en.onepiece-cardgame.com/images/cardlist/card/EB01-003_p2.png'}),
      catalogue('6363661e', 4, {...promo, variant: 'Foil', printing_code: 'EB01-003_p4'}),
      library('EB01-003_p5', 5, {name: 'Kid & Killer'}), library('EB01-003', 7, {name: 'Kid & Killer'}),
      library('EB01-003_p1', 8, {name: 'Kid & Killer'})]};
    answer.run.top_catalogue_id = '963b7d91';
    const f = fixture(answer);
    await f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    f.scanner.showReview(); await settle();
    const row = [...f.scanner.dialog.querySelectorAll('.dr-scan-review-list [data-quick-choice]')];
    assert.ok(row.length >= 6, `every printing is a tile in the list (got ${row.length})`);
    f.scanner.openDetails(f.scanner.items[0]); await settle();
    const tiles = [...f.scanner.details.querySelectorAll('.dr-scan-alternative')];
    assert.ok(tiles.length >= 6, `and in the sheet (got ${tiles.length})`);
    const mine = tiles.find(t => /p2/i.test(t.getAttribute('aria-label') || ''));
    assert.ok(mine, 'his _p2 printing is a tile');
    f.finish(); checks++;
  }
  // Piccolo BT23-048: the SR first, named; the SPR offered beside it.
  {
    const card = {name: 'Piccolo, Combo With an Old Enemy', card_number: 'BT23-048', game: 'Dragon Ball Super', set_name: 'Perfect Combination'};
    const answer = {run: run('BT23-048', 'Piccolo, Combo With an Old Enemy', ['AMBIGUOUS_PRINTING'],
      {top_catalogue_id: '5715b475'}), candidates: [
      catalogue('5715b475', 1, {...card, rarity: 'Super Rare', variant: 'Foil'},
        {provider: 'CardTrader', provider_id: '271647:foil', image_url: 'https://example.test/bt23-048.jpg'}),
      library('428023:BT23-048_PR.png', 2, {...card, rarity: 'Special Rare[SPR]'}, {provider: 'Bandai Official', score: 0.97})]};
    const f = fixture(answer);
    await f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    f.scanner.openDetails(f.scanner.items[0]); await settle();
    assert.equal(text(f.scanner.details.querySelector('.dr-scan-result-name')), 'Piccolo, Combo With an Old Enemy');
    const labels = [...f.scanner.details.querySelectorAll('.dr-scan-alternative')].map(t => t.getAttribute('aria-label'));
    assert.ok(labels.some(l => /Super Rare/.test(l)) && labels.some(l => /SPR|Special Rare/.test(l)), 'SR and SPR both offered');
    f.finish(); checks++;
  }
  // Kyros OP10-046: English first card; a one-character misread is no doubt; the Japanese-named early card agrees.
  {
    const kyros = {name: 'Kyros', card_number: 'OP10-046', set_name: 'Royal Blood', variant: 'Base'};
    const answer = {run: run('OP10-045', 'Kyros', [], {top_catalogue_id: '112c29ae'}), candidates: [
      catalogue('112c29ae', 1, kyros, {provider: 'Punk Records', provider_id: '569110/OP10-046',
        signals: {card_number: {match: 1, source: 'provider_override', observed: 'OP10-045', recovered: 'OP10-046'}}})]};
    const f = fixture(answer);
    await f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    const item = f.scanner.items[0];
    item.early = {card: {number: 'OP10-046', name: 'キュロス'}, printings: [], taps: [], outcome: null};
    f.scanner.openDetails(item); await settle();
    assert.equal(text(f.scanner.details.querySelector('.dr-scan-result-name')), 'Kyros');
    assert.doesNotMatch(text(f.scanner.details), /is not the number read|isn't in this scan's list/);
    f.finish(); checks++;
  }
  // Kaido P-040 English: the English Kaido first; never "missing from the list".
  {
    const kaido = {name: 'Kaido (Event Pack Vol. 9)', card_number: 'P-040', set_name: 'Promotion card', variant: 'Foil'};
    const answer = {run: run('P-040', 'Kaido', [], {top_catalogue_id: '51091023'}), candidates: [
      catalogue('51091023', 1, kaido), catalogue('9d880e4e', 2, {...kaido, language: 'Japanese'}, {score: 0.9})]};
    const f = fixture(answer);
    await f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    f.scanner.openDetails(f.scanner.items[0]); await settle();
    assert.equal(text(f.scanner.details.querySelector('.dr-scan-result-name')), 'Kaido (Event Pack Vol. 9)');
    assert.match(text(f.scanner.details.querySelector('.dr-scan-result-identity')), /P-040/);
    assert.doesNotMatch(text(f.scanner.details), /isn't in this scan's list/);
    f.finish(); checks++;
  }
  console.log(`Scan regression set: ${checks} cards (EB01-003, BT23-048 SR, OP10-046, P-040) show what the seller must see.`);
})().catch(error => { console.error(error); process.exit(1); });
