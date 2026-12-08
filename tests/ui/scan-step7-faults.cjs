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
  // Mobile live check, 8 Dec (lead's rule): no two version tiles on one sheet share a label. Shaped on the live
  // EB01-003 answer: the version row read "Foil · Foil · Parallel 2 · Foil" (two catalogue rows identical, one other
  // set, one library version). Synthetic ids; pictures come through the run's own image route, so none has a URL.
  {
    const k = (n, extra) => ({id: `k-${n}`, catalogue_id: `kid-${n}`, rank: n, score: 0.97 - n * 0.001, source_kind: 'CATALOGUE',
      image_url: null, candidate_snapshot: {name: 'Kid & Killer', game: 'One Piece', set_name: 'Promotion card', card_number: 'EB01-003',
        language: 'English', variant: 'Foil', rarity: 'Rare', product_type: 'CARD', image_url: null, ...extra}});
    const candidates = [k(1), k(2, {name: 'Kid & Killer (Regional Pack)', set_name: 'One Piece Promotion Cards', rarity: 'R'}),
      k(3, {variant: 'EB01-003_p2', art_treatment: 'Parallel 2'}), k(4), k(5, {set_name: '569901'}), k(6, {set_name: '569902'})];
    const f = fixture({run: {id: 'run-1', decision: 'NEEDS_REVIEW', top_catalogue_id: 'kid-1', risk_flags: ['TIED_PRINTINGS'],
      ai_observation: {object_type: 'CARD', game: 'One Piece', language: 'English', name_guess: 'Kid & Killer', card_number: 'EB01-003'}},
      candidates});
    await f.scanner.recognise('data:image/jpeg;base64,AA==');
    f.scanner.showReview(); await settle();
    const row = [...f.scanner.dialog.querySelectorAll('[data-quick-choice] .dr-scan-version-label')].map(n => n.textContent);
    assert.ok(row.length >= 3, `version row drawn: ${row.join(' | ')}`);
    assert.equal(new Set(row).size, row.length, `no two version tiles alike: ${row.join(' | ')}`);
    for (const label of row) assert.doesNotMatch(label, /5699\d\d/, `no internal number: ${label}`);
    f.scanner.openDetails(f.scanner.items[0]); await settle();
    const shown = () => tiles(f.scanner);
    const shortlist = shown();
    assert.equal(new Set(shortlist).size, shortlist.length, `details list: ${shortlist.join(' | ')}`);
    [...f.scanner.details.querySelectorAll('button')].find(b => /Show other suggestions/.test(b.textContent))?.click(); await settle();
    const everything = shown();
    assert.ok(everything.length >= shortlist.length);
    assert.equal(new Set(everything).size, everything.length, `every suggestion: ${everything.join(' | ')}`);
    for (const label of everything) assert.doesNotMatch(label, /5699\d\d/, `no internal number: ${label}`);
    // The helpers themselves: the picture's own _pN numbers when every tile has one, else the place.
    const {versionLabels} = f.w.DropRateScanner;
    const lib = n => ({provider_id: `EB01-003_p${n}`, candidate_snapshot: {art_treatment: 'Same art'}});
    const libs = [lib(2), lib(3), lib(4)];
    assert.deepEqual(libs.map(c => versionLabels(libs).get(c)), ['Same art · Version 2', 'Same art · Version 3', 'Same art · Version 4']);
    const mixed = [lib(2), {provider_id: 'EB01-003', candidate_snapshot: {art_treatment: 'Same art'}}];
    assert.deepEqual(mixed.map(c => versionLabels(mixed).get(c)), ['Same art · Version 1', 'Same art · Version 2']);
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
  console.log(`Overnight step 7: ${checks} version-tile, no-alike-label and Korean wording checks passed.`);
})().catch(error => { console.error(error); process.exit(1); });
