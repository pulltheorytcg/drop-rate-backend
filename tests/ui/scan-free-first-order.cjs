/* 8 Dec 2026 (Sunny's recording): a free-reader answer the server puts first must be the card the phone
   shows first. The server gave it rank 0 and the phone sorted with `rank || 9999`, so it went LAST.
   The real scanner script runs in jsdom; only the network is a fake. */
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const base = path.join(__dirname, '../../backend/app/static');
const source = fs.readFileSync(path.join(base, 'scanner-flow.js'), 'utf8');
const priceSource = fs.readFileSync(path.join(base, 'reference-value-display.js'), 'utf8');
let checks = 0;

function fixture(request) {
  const dom = new JSDOM('<button id="launch">Scan</button>', {url: 'https://example.test', runScripts: 'outside-only', pretendToBeVisual: true});
  const w = dom.window;
  w.HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  w.HTMLDialogElement.prototype.close = function () { this.open = false; };
  w.HTMLMediaElement.prototype.play = async () => {};
  w.URL.createObjectURL = () => 'blob:preview'; w.URL.revokeObjectURL = () => {};
  const fetched = [];
  w.fetch = async url => { fetched.push(String(url)); return {ok: false}; };
  w.eval(priceSource); w.eval(source);
  const scanner = new w.DropRateScanner.Scanner({role: 'seller',
    session: () => ({access_token: 'test-token', user: {id: 'account-a'}}),
    request: async (url, options = {}) => request(url, options), afterSave: async () => {}, viewInventory: () => {}});
  return {scanner, fetched, finish: () => { scanner.destroy(); w.close(); }};
}

const card = (n, rank, extra = {}) => ({id: `candidate-${n}`, catalogue_id: `card-${n}`, rank, score: 0.9 - n * 0.01,
  source_kind: 'CATALOGUE', candidate_snapshot: {name: `Card ${n}`, game: 'Pokemon', set_name: 'Set', card_number: `${n}/197`,
    language: 'English', product_type: 'CARD'}, ...extra});
const scan = (candidates, extra = {}) => ({run: {id: 'run-1', decision: 'EXACT_CANDIDATE', top_catalogue_id: 'card-1',
  ai_observation: {object_type: 'CARD', game: 'Pokemon', language: 'English'}}, candidates, ...extra});
const shownFirst = async f => { await f.scanner.recognise('data:image/jpeg;base64,AA=='); return f.scanner.items[0].candidates[0].id; };

(async () => {
  // The server's order after the fix: the free card first, ranks 1..n.
  {
    const f = fixture(async () => scan([card(3, 1, {free_first: true}), card(1, 2), card(2, 3)]));
    assert.equal(await shownFirst(f), 'candidate-3', 'the free card is shown first');
    f.finish(); checks++;
  }
  // An answer from a server before the fix (free card at rank 0) is still shown first, never last.
  {
    const f = fixture(async () => scan([card(1, 1), card(2, 2), card(3, 0, {free_first: true})]));
    assert.equal(await shownFirst(f), 'candidate-3', 'rank 0 sorts first, not as 9999');
    f.finish(); checks++;
  }
  // A CardSight suggestion of another card comes second, labelled; the free card stays first.
  {
    const f = fixture(async () => scan([card(3, 1, {free_first: true}), card(1, 2), card(2, 3)],
      {assist_suggestion: {candidate_id: 'candidate-2', label: 'Suggested by CardSight', auto_confirmed: false}}));
    await f.scanner.recognise('data:image/jpeg;base64,AA==');
    assert.equal(f.scanner.items[0].candidates.map(c => c.id).join(','), 'candidate-3,candidate-2,candidate-1');
    f.finish(); checks++;
  }
  // Without a free answer, CardSight's suggestion is first as before.
  {
    const f = fixture(async () => scan([card(1, 1), card(2, 2)],
      {assist_suggestion: {candidate_id: 'candidate-2', label: 'Suggested by CardSight', auto_confirmed: false}}));
    assert.equal(await shownFirst(f), 'candidate-2');
    f.finish(); checks++;
  }
  // Sunny's 10 free-first scans of 8 Dec (tests/fixtures/free_first_replay_20261208.json, the server's answer
  // after free_first.apply): the card the sheet shows first is the free reader's card, by name, number,
  // set and picture.
  const replay = JSON.parse(fs.readFileSync(path.join(__dirname, '../fixtures/free_first_replay_20261208.json'), 'utf8')).scans;
  assert.equal(replay.length, 10);
  for (const scanCase of replay) {
    const f = fixture(async () => ({run: {id: 'run-1', decision: 'EXACT_CANDIDATE', top_catalogue_id: scanCase.served[0].catalogue_id,
      ai_observation: {object_type: 'CARD', language: scanCase.served[0].candidate_snapshot.language || 'English'}},
      candidates: scanCase.served, free_reader: {accepted: true, shown_first: true, candidate_id: scanCase.expected_first}}));
    await f.scanner.recognise('data:image/jpeg;base64,AA==');
    const item = f.scanner.items[0];
    const expected = scanCase.served.find(c => c.id === scanCase.expected_first);
    assert.equal(item.candidates[0].id, scanCase.expected_first, `${scanCase.record.snapped_number}: first in the list`);
    f.scanner.openDetails(item);
    const sheet = f.scanner.details;
    const shownName = sheet.querySelector('.dr-scan-result-name').textContent;
    assert.ok(shownName.includes(expected.candidate_snapshot.name), `${scanCase.record.snapped_number}: name ${shownName}`);
    const identity = sheet.querySelector('.dr-scan-result-identity')?.textContent || '';
    if (expected.candidate_snapshot.card_number) assert.ok(identity.includes(expected.candidate_snapshot.card_number), `number in ${identity}`);
    if (expected.candidate_snapshot.set_name) assert.ok(identity.includes(expected.candidate_snapshot.set_name), `set in ${identity}`);
    const pictures = [...sheet.querySelectorAll('.dr-scan-photo-pair img')].map(img => img.getAttribute('src') || '');
    // The first card's own picture, asked for through our image proxy (8 Dec: never the publisher's URL first).
    assert.ok(f.fetched.some(url => url.includes(`/candidates/${scanCase.expected_first}/image`)), `picture ${f.fetched.join(',')}`);
    assert.ok(!pictures.some(src => /^https?:\/\//.test(src)), `no raw external picture: ${pictures.join(',')}`);
    f.finish();
  }
  checks++;
  // Every client list that sorts by rank treats 0 as a rank, not as missing.
  for (const name of ['scanner-flow.js', 'owner-recognition.js', 'recognition-scanner.js']) {
    assert.doesNotMatch(fs.readFileSync(path.join(base, name), 'utf8'), /rank \|\| 9999/, name);
  }
  checks++;
  console.log(`Free-first order: ${checks} first-card, old-rank-0, CardSight-second, 10-scan replay and sort-rule checks passed.`);
})().catch(error => { console.error(error); process.exit(1); });
