// Founders page: "Cards with no picture" (7 Dec 2026). Hidden until founder access; Show loads the
// read-only counts by game and language as text, never HTML.
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const source = fs.readFileSync(path.join(__dirname, '../../backend/app/static/founder-missing-pictures.js'), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));

(async () => {
  const dom = new JSDOM(`<div id="business-content"><section class="founder-control-groups"></section></div>`,
    {url: 'https://example.test/owner#founders', runScripts: 'outside-only'});
  const w = dom.window, calls = [];
  w.eval(`var apiRequest = async (url, options = {}) => window.__api(url, options);`);
  w.__api = async url => {
    calls.push(url);
    return {mode: 'READ_ONLY', catalogue_no_picture: 40, library_no_picture: 3553,
      catalogue: [{game: 'One Piece', language: 'English', total: 121, no_picture: 40},
                  {game: 'Dragon Ball Super', language: 'English', total: 28, no_picture: 0}],
      library: [{system_code: '<b>POKEMON_TCG</b>', language: 'Japanese', total: 13361, no_picture: 2971}]};
  };
  w.eval(source);
  assert.equal(w.document.querySelector('[aria-label="Cards with no picture"]'), null, 'nothing before founder access');
  w.document.dispatchEvent(new w.CustomEvent('hub:founder-access', {detail: {allowed: true}}));
  const panel = w.document.querySelector('[aria-label="Cards with no picture"]');
  assert.ok(panel && !panel.hidden);
  assert.equal(calls.length, 0, 'loads only on request');
  panel.querySelector('button').click(); await tick(); await tick();
  assert.deepEqual(calls, ['/api/v1/founder/library/missing-pictures']);
  const items = [...panel.querySelectorAll('li')].map(li => li.textContent);
  assert.deepEqual(items, ['Catalogue: One Piece · English: 40 of 121 with no picture',
    'Library: <b>POKEMON_TCG</b> · Japanese: 2,971 of 13,361 with no picture']);
  assert.equal(panel.querySelector('li b'), null, 'text, never HTML');
  assert.match(panel.querySelector('[role="status"]').textContent, /^Catalogue cards with no picture: 40\. Library printings with no picture: 3,553\.$/);
  w.document.dispatchEvent(new w.CustomEvent('hub:founder-access', {detail: {allowed: false}}));
  assert.equal(panel.hidden, true); assert.equal(panel.querySelectorAll('li').length, 0);
  assert.doesNotMatch(source, /innerHTML/);
  dom.window.close();
  console.log('PASS founder missing pictures: founder only, on request, counts by game and language, text only');
})().catch(error => { console.error(error); process.exit(1); });
