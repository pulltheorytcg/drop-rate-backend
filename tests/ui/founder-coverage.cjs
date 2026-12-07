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
  w.__api = async url => {
    calls.push(url);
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
  assert.deepEqual(calls, ['/api/v1/founder/library/coverage']);
  const items = [...panel.querySelectorAll('li')].map(li => li.textContent);
  assert.deepEqual(items, [
    'Held: ONE_PIECE_CARD_GAME · Japanese: 101 items, 2 no picture, 66 no price, 2 neither',
    'Catalogue only: <b>MANGA</b> · English: 780 items, 780 no picture, 779 no price, 779 neither']);
  assert.equal(panel.querySelector('li b'), null, 'text, never HTML');
  assert.match(panel.querySelector('[role="status"]').textContent, /^Held by sellers: 1,320 items, 17 with no picture, 188 with no price\.$/);
  w.document.dispatchEvent(new w.CustomEvent('hub:founder-access', {detail: {allowed: false}}));
  assert.equal(panel.hidden, true); assert.equal(panel.querySelectorAll('li').length, 0);
  assert.doesNotMatch(source, /innerHTML/);
  dom.window.close();
  console.log('PASS founder coverage: founder only, on request, held first, text only');
})().catch(error => { console.error(error); process.exit(1); });
