// Founders page: "Picture and price coverage" (7 Dec 2026). Hidden until founder access; Show loads
// the read-only counts by line and language, held rows first, as text, never HTML.
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const source = fs.readFileSync(path.join(__dirname, '../../backend/app/static/founder-coverage.js'), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));

(async () => {
  const dom = new JSDOM(`<div id="business-content"><section class="founder-control-groups"></section></div>`,
    {url: 'https://example.test/owner#founders', runScripts: 'outside-only'});
  const w = dom.window, calls = [];
  w.eval(`var apiRequest = async (url, options = {}) => window.__api(url, options);`);
  let whole = {mode: 'READ_ONLY', status: 'COMPLETE', enabled: true, started_at: '2026-12-12T04:00:00+00:00', report: {
    measured_at: '2026-12-12T04:00:00+00:00',
    card_totals: {printings: 71901, with_picture: 68372, ebay_3_sellers: 223, cardmarket: 28600, guide_not_accepted: 6000, no_price: 37078},
    cards: [{line: 'ONE_PIECE_CARD_GAME', language: 'Japanese', printings: 5032, with_picture: 5032, ebay_3_sellers: 1, cardmarket: 0,
             guide_not_accepted: 1917, no_price: 3114, cardmarket_median_age_hours: 19.2, searchable: true, scannable: true, sellable: true},
            {line: '<i>NEW</i>', language: 'Unknown', printings: 3, with_picture: 3, ebay_3_sellers: 0, cardmarket: 0,
             guide_not_accepted: 0, no_price: 3, cardmarket_median_age_hours: null, searchable: true, scannable: false, sellable: false}],
    sealed: [{system_code: 'POKEMON_TCG', language: 'Unknown', products: 2952, with_picture: 2952, priced: 2168, median_age_hours: 20}],
    guide_only: [{system_code: 'MAGIC_THE_GATHERING', guides: 146462, in_date: 146462, newest_file_at: '2026-12-11T01:42:26+00:00',
                  searchable: false, scannable: false, sellable: false}],
    catalogue_only: [{product_type: 'COMIC', game: 'Manga', products: 805, held: 0}]}};
  w.__api = async url => {
    calls.push(url);
    if (url.endsWith('/whole-catalogue')) return whole;
    return {mode: 'READ_ONLY',
      totals: {held: {total: 1320, no_picture: 17, no_price: 188, neither: 13}},
      rows: [{line: 'ONE_PIECE_CARD_GAME', language: 'Japanese', held: true, total: 101, no_picture: 2, no_price: 66, neither: 2},
             {line: 'POKEMON_TCG', language: 'English', held: true, total: 227, no_picture: 0, no_price: 0, neither: 0},
             {line: '<b>MANGA</b>', language: 'English', held: false, total: 780, no_picture: 780, no_price: 779, neither: 779}]};
  };
  w.eval(source);
  assert.equal(w.document.querySelector('[aria-label="Picture and price coverage"]'), null, 'nothing before founder access');
  w.document.dispatchEvent(new w.CustomEvent('hub:founder-access', {detail: {allowed: true}}));
  const panel = w.document.querySelector('[aria-label="Picture and price coverage"]');
  assert.ok(panel && !panel.hidden);
  assert.equal(calls.length, 0, 'loads only on request');
  panel.querySelector('button').click(); await tick(); await tick();
  assert.deepEqual(calls, ['/api/v1/founder/library/coverage', '/api/v1/founder/library/coverage/whole-catalogue']);
  const items = [...panel.querySelectorAll('li')].map(li => li.textContent);
  assert.deepEqual(items, [
    'Held: ONE_PIECE_CARD_GAME · Japanese: 101 items, 2 no picture, 66 no price, 2 neither',
    'Catalogue only: <b>MANGA</b> · English: 780 items, 780 no picture, 779 no price, 779 neither']);
  assert.equal(panel.querySelector('li b'), null, 'text, never HTML');
  assert.match(panel.querySelector('[role="status"]').textContent, /^Held by sellers: 1,320 items, 17 with no picture, 188 with no price\.$/);
  // Plan 28 stage 0: the whole-catalogue table, one row per library line, sealed, guide-only and catalogue-only line.
  const rows = [...panel.querySelectorAll('.founder-coverage-whole tbody tr')].map(tr => [...tr.cells].map(td => td.textContent));
  assert.equal(panel.querySelectorAll('.founder-coverage-whole thead th').length, 10);
  assert.deepEqual(rows[0], ['One Piece', 'Japanese', '5,032', '5,032', '1', '0', '1,917', '3,114', '0.8 days', 'Yes / Yes / Yes']);
  assert.deepEqual(rows[1], ['<i>NEW</i>', 'Unknown', '3', '3', '0', '0', '0', '3', '–', 'Yes / No / No']);
  assert.equal(panel.querySelector('.founder-coverage-whole i'), null, 'table cells are text, never HTML');
  assert.equal(panel.querySelector('.founder-coverage-whole tbody td:nth-child(6)').dataset.label, 'Cardmarket', 'mobile card labels');
  assert.deepEqual(rows[2].slice(0, 6), ['Pokémon sealed', 'Unknown', '2,952', '2,952', '0', '2,168']);
  assert.deepEqual([rows[3][0], rows[3][6], rows[3][8], rows[3][9]], ['Magic: The Gathering', '146,462', 'file 11 Dec, 01:42 UTC', 'No / No / No']);
  assert.deepEqual([rows[4][0], rows[4][9]], ['Manga (comic)', 'held 0']);
  assert.match(panel.querySelector('.founder-coverage-whole-status').textContent,
    /^Card library: 71,901 printings, 68,372 with a picture, 223 priced by eBay, 28,600 by Cardmarket, 37,078 with no price\. Measured 12 Dec, 04:00 UTC\.$/);
  // Switched off and never measured: says so, no table.
  whole = {mode: 'READ_ONLY', status: 'NOT_MEASURED', enabled: false, report: null};
  panel.querySelector('button').click(); await tick(); await tick(); await tick();
  assert.equal(panel.querySelector('.founder-coverage-whole').hidden, true);
  assert.equal(panel.querySelector('.founder-coverage-whole-status').textContent, 'Not measured: the daily measurement is switched off.');
  w.document.dispatchEvent(new w.CustomEvent('hub:founder-access', {detail: {allowed: false}}));
  assert.equal(panel.hidden, true); assert.equal(panel.querySelectorAll('li').length, 0);
  assert.doesNotMatch(source, /innerHTML/);
  dom.window.close();
  console.log('PASS founder coverage: founder only, on request, held first, whole-catalogue table, text only');
})().catch(error => { console.error(error); process.exit(1); });
