// Scan bench step B version lines (live check, 11 Dec 2026): a set shown as a bare id ("550107"), a version line
// repeating the set name shown under it ("Alt art – BOOSTER PACK -TWO LEGENDS- [OP-08]"), and two versions reading
// exactly the same. Now: no bare ids; the version line drops a set name the set line already shows (a promo reads
// "Promo (stamp not known)"); versions that still read the same show their reference; one printing twice is shown once.
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const source = fs.readFileSync(path.join(__dirname, '../../backend/app/static/founder-scan-bench.js'), 'utf8');
const tick = async (n = 4) => { for (let i = 0; i < n; i++) await new Promise(resolve => setTimeout(resolve, 3)); };

(async () => {
  const dom = new JSDOM(`<head></head><body><div id="business-content"><section class="founder-control-groups"></section></div></body>`,
    {url: 'https://example.test/owner#founders', runScripts: 'outside-only', pretendToBeVisual: true});
  const w = dom.window;
  w.eval(`var state = {session: {access_token: "t"}}; var apiRequest = async (url, options = {}) => window.__api(url, options);`);
  w.URL.createObjectURL = () => 'blob:x'; w.URL.revokeObjectURL = () => {};
  w.fetch = async () => ({ok: true, blob: async () => new w.Blob(['x'])});
  const P = (id, extra) => ({candidate_id: id, pkey: id, language: 'English', image_url: null, ...extra});
  const printings = [
    P('a', {set_code: 'OP08', set_name: 'BOOSTER PACK -TWO LEGENDS- [OP-08]', printing_label: 'Alt art – BOOSTER PACK -TWO LEGENDS- [OP-08]', provider_id: 'OP08-001_p1'}),
    P('b', {set_code: null, set_name: '550107', printing_label: '550107', provider_id: 'OP08-001'}),
    P('c', {set_code: 'P', set_name: 'Promotion card', printing_label: 'Same art, different release', provider_id: 'P-001_p1'}),
    P('d', {set_code: 'P', set_name: 'Promotion card', printing_label: 'Same art, different release', provider_id: 'P-001_p2'}),
    P('e', {set_code: 'P', set_name: 'Promotion card', printing_label: 'Same art, different release', provider_id: 'P-001_p2', provider: undefined}),
    P('f', {set_code: null, set_name: 'プロモーションカード', language: 'Japanese', printing_label: 'Promo – プロモーションカード (stamp not known)', provider_id: 'P-002_p1'}),
  ];
  w.__api = async url => {
    if (url.startsWith('/api/v1/founder/scan-bench/queue?')) {
      return {items: [{run_id: 'r1', queue_reason: 'UNLABELLED', photo_url: '/api/v1/founder/scan-bench/photo/r1',
        cards: [{game: 'ONE_PIECE_CARD', card_number: 'OP08-001', name: 'Luffy', printings}]}],
        remaining: 1, remaining_by_group: {UNLABELLED: 1}, done: 0, labelled: {}, disputed: 0, blind: true};
    }
    throw new Error(`unexpected ${url}`);
  };
  w.eval(source);
  const doc = w.document;
  doc.dispatchEvent(new w.CustomEvent('hub:founder-access', {detail: {allowed: true}}));
  [...doc.querySelectorAll('[aria-label="Scan bench labelling"] button')].find(b => b.textContent === 'Open scan bench').click();
  await tick(12);
  const bench = doc.querySelector('.dr-bench[aria-label="Scan bench"]');
  const tiles = [...bench.querySelectorAll('.dr-bench-version')];
  const facts = tiles.map(tile => [...tile.querySelectorAll('.dr-bench-fact')].map(f => f.textContent));
  // the very same printing twice (P-001_p2) is shown once
  assert.equal(tiles.length, 5, JSON.stringify(facts));
  // (b) the version line drops the set name the set line already shows
  assert.deepEqual(facts[0].slice(0, 2), ['Alt art', 'OP08 · BOOSTER PACK -TWO LEGENDS- [OP-08]']);
  // (a) never a bare id
  assert.deepEqual(facts[1].slice(0, 2), ['Base', 'Set not known']);
  assert.ok(!facts.flat().some(text => /\b550107\b/.test(text)), 'no bare set id anywhere');
  // (c) versions that read the same show their reference
  assert.deepEqual(facts[2], ['Same art, different release', 'P · Promotion card', 'English', 'Ref P-001_p1']);
  assert.deepEqual(facts[3], ['Same art, different release', 'P · Promotion card', 'English', 'Ref P-001_p2']);
  // the promo line is short and on one line (the full text on hover)
  assert.equal(facts[4][0], 'Promo (stamp not known)');
  assert.equal(tiles[4].querySelector('.dr-bench-fact-version').title, 'Promo (stamp not known)');
  // "Right card, but my language/version isn't listed" (11 Dec): its own choice under the versions, card level.
  const notListed = bench.querySelector('.dr-bench-not-listed');
  assert.equal(notListed.textContent, "Right card, but my language/version isn't listed");
  const barButtons = [...bench.querySelectorAll('.dr-bench-bar button')].filter(b => !b.hidden && !b.closest('.dr-bench-compare'));
  assert.equal(barButtons.length, 3, 'the bar keeps three buttons');
  w.__labels = [];
  const api = w.__api;
  w.__api = async (url, options) => {
    if (url === '/api/v1/founder/scan-bench/label') { w.__labels.push(JSON.parse(options.body)); return {label_id: 'L1'}; }
    return api(url, options);
  };
  notListed.click();
  await tick(8);
  assert.equal(w.__labels.length, 1);
  assert.equal(w.__labels[0].level, 'CARD');
  assert.equal(w.__labels[0].picked_via, 'VERSION_NOT_LISTED_BUTTON');
  console.log('founder-scan-bench-labels: ok');
})().catch(error => { console.error(error); process.exit(1); });
