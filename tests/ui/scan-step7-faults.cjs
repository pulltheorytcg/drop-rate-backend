/* Overnight 6-7 Dec 2026, step 7. (1) The sheet showed two versions of one number with the same line
   ("OP08-118 · English · Parallel" twice), under "Closest matches". Each tile now adds what tells it
   apart, identical records with the same picture are shown once, and the heading asks "Which version
   is it?" whenever two tiles carry one number. (2) A Korean card with nothing to suggest
   said "We couldn't recognise this card"; it now says Korean cards are not sold yet. The real scanner runs in jsdom; only the network is fake. */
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
  const scanner = new w.DropRateScanner.Scanner({role: 'seller',
    session: () => ({access_token: 'test-token', user: {id: 'account-a'}}),
    request: async url => (url.endsWith('/resolve') ? scanResult : {}),
    afterSave: async () => {}, viewInventory: () => {}});
  return {w, scanner, finish: () => { scanner.destroy(); w.close(); }};
}

const card = (n, extra = {}, image = `https://example.test/op08-118-${n}.png`) => ({id: `c-${n}`, catalogue_id: `card-${n}`, rank: n,
  score: 0.97 - n * 0.005, source_kind: 'CATALOGUE', image_url: image,
  candidate_snapshot: {name: 'Kaido', game: 'One Piece', set_name: 'Two Legends', card_number: 'OP08-118', language: 'English',
    variant: 'Parallel', product_type: 'CARD', image_url: image, ...extra}});
const scan = candidates => ({run: {id: 'run-1', decision: 'NEEDS_REVIEW', top_catalogue_id: 'card-1', risk_flags: [],
  ai_observation: {object_type: 'CARD', game: 'One Piece', language: 'English', name_guess: 'Kaido', card_number: 'OP08-118'}},
  candidates});
const tiles = scanner => [...scanner.details.querySelectorAll('.dr-scan-alternative .dr-scan-candidate-meta')].map(n => n.textContent);
const heading = scanner => scanner.details.querySelector('.dr-scan-choices .dr-scan-results-label')?.textContent || '';

(async () => {
  // Two versions with the same line: the rarity tells them apart, and the sheet asks which version.
  {
    const f = fixture(scan([card(1, {rarity: 'SEC'}), card(2, {rarity: 'SP'})]));
    await f.scanner.recognise('data:image/jpeg;base64,AA=='); f.scanner.openDetails(f.scanner.items[0]); await settle();
    const lines = tiles(f.scanner);
    assert.equal(lines.length, 2); assert.notEqual(lines[0], lines[1], lines.join(' / '));
    assert.match(lines[0], /SEC$/); assert.match(lines[1], /SP$/);
    assert.match(heading(f.scanner), /^Which version is it\?/);
    f.finish(); checks++;
  }
  // The same record twice with the same picture: shown once.
  {
    const same = 'https://example.test/same.png';
    const f = fixture(scan([card(1, {}, same), card(2, {}, same)]));
    await f.scanner.recognise('data:image/jpeg;base64,AA=='); f.scanner.openDetails(f.scanner.items[0]); await settle();
    assert.equal(tiles(f.scanner).length, 1, 'identical records with one picture are not a question');
    f.finish(); checks++;
  }
  // The same record with different artwork: both shown, numbered by artwork.
  {
    const f = fixture(scan([card(1), card(2)]));
    await f.scanner.recognise('data:image/jpeg;base64,AA=='); f.scanner.openDetails(f.scanner.items[0]); await settle();
    const lines = tiles(f.scanner);
    assert.equal(lines.length, 2); assert.match(lines[0], /Artwork 1$/); assert.match(lines[1], /Artwork 2$/);
    f.finish(); checks++;
  }
  // Different cards (different numbers) keep their lines and the plain heading.
  {
    const other = card(2, {name: 'Shanks', card_number: 'OP09-004'});
    const f = fixture(scan([card(1), other]));
    await f.scanner.recognise('data:image/jpeg;base64,AA=='); f.scanner.openDetails(f.scanner.items[0]); await settle();
    assert.ok(tiles(f.scanner).every(line => !/Artwork|SEC|SP$/.test(line)));
    f.finish(); checks++;
  }
  // A Korean card with nothing to suggest is named and told plainly, never "couldn't recognise", no search.
  {
    const korean = {run: {id: 'run-k', decision: 'NEEDS_REVIEW', top_catalogue_id: null, risk_flags: [],
      ai_observation: {object_type: 'CARD', game: 'Pokemon', language: 'Korean', name_guess: '켄타로스', name_english_guess: 'Tauros',
        card_number: '067/083'}}, candidates: []};
    const f = fixture(korean);
    await f.scanner.recognise('data:image/jpeg;base64,AA=='); f.scanner.openDetails(f.scanner.items[0]); await settle();
    const text = f.scanner.details.textContent;
    assert.match(text, /Korean cards are not sold on Drop Rate yet\./);
    assert.doesNotMatch(text, /couldn't recognise/);
    assert.equal(f.scanner.details.querySelector('[data-scan-search]'), null, 'no search to add it as another language');
    f.finish(); checks++;
  }
  console.log(`Overnight step 7: ${checks} version-tile and Korean wording checks passed.`);
})().catch(error => { console.error(error); process.exit(1); });
