// Founders page: "Cards with an unknown finish" (7 Dec 2026). Founder only, loads on request; one tap
// per copy posts the finish to /api/v1/inventory/{id}/finish; listed copies get no buttons; text only.
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const source = fs.readFileSync(path.join(__dirname, '../../backend/app/static/founder-finish-pick.js'), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));

(async () => {
  const dom = new JSDOM(`<div id="business-content"><section class="founder-control-groups"></section></div>`,
    {url: 'https://example.test/owner#founders', runScripts: 'outside-only'});
  const w = dom.window, calls = [];
  w.eval(`var apiRequest = async (url, options = {}) => window.__api(url, options);`);
  w.__api = async (url, options) => {
    calls.push([url, options && options.body ? JSON.parse(options.body) : null]);
    if (url.includes('/finish') && !url.endsWith('/finish-pick')) return {inventory_id: 'i1', catalogue_id: 'c9', finish: 'Reverse Holofoil'};
    return {mode: 'READ_ONLY', count: 3, items: [
      {inventory_id: 'i1', name: 'Seel <b>x</b>', card_number: '021/094', set_name: 'Phantasmal Flames', language: 'English',
       system_code: 'POKEMON_TCG', listed: false, image_url: 'https://img.example/seel.png', finishes: ['Normal', 'Holofoil', 'Reverse Holofoil']},
      {inventory_id: 'i2', name: 'Koby', card_number: 'OP16-064', set_name: 'The Time of Battle', language: 'English',
       system_code: 'ONE_PIECE_CARD_GAME', listed: false, image_url: null, finishes: ['Normal', 'Foil']},
      {inventory_id: 'i3', name: 'Goku', card_number: 'FB01-139', set_name: 'Awakened Pulse', language: 'English',
       system_code: 'DRAGON_BALL_SUPER_FUSION_WORLD', listed: true, image_url: null, finishes: ['Normal', 'Foil']}]};
  };
  w.eval(source);
  assert.equal(w.document.querySelector('[aria-label="Cards with an unknown finish"]'), null, 'nothing before founder access');
  w.document.dispatchEvent(new w.CustomEvent('hub:founder-access', {detail: {allowed: true}}));
  const panel = w.document.querySelector('[aria-label="Cards with an unknown finish"]');
  assert.ok(panel && !panel.hidden);
  assert.equal(calls.length, 0, 'loads only on request');
  panel.querySelector('button').click(); await tick(); await tick();
  assert.deepEqual(calls.map(c => c[0]), ['/api/v1/founder/library/finish-pick']);
  const items = panel.querySelectorAll('li');
  assert.equal(items.length, 3);
  assert.deepEqual([...items[0].querySelectorAll('button')].map(b => b.textContent), ['Normal', 'Holofoil', 'Reverse Holofoil']);
  assert.deepEqual([...items[1].querySelectorAll('button')].map(b => b.textContent), ['Normal', 'Foil'], "the game's finishes only");
  assert.equal(items[2].querySelectorAll('button').length, 0, 'a listed copy gets no buttons');
  assert.match(items[2].textContent, /take it off sale/);
  assert.equal(panel.querySelector('li b'), null, 'text, never HTML');
  assert.equal(items[0].querySelector('img').getAttribute('src'), 'https://img.example/seel.png');
  assert.equal(panel.querySelector('[role="status"]').textContent, '3 copy(ies) with an unknown finish. Nothing has changed yet.');
  [...items[0].querySelectorAll('button')].find(b => b.textContent === 'Reverse Holofoil').click(); await tick(); await tick();
  assert.deepEqual(calls[1], ['/api/v1/inventory/i1/finish', {finish: 'Reverse Holofoil'}]);
  assert.equal(items[0].querySelector('.founder-finish-result').textContent, 'Saved: Reverse Holofoil');
  assert.ok([...items[0].querySelectorAll('button')].every(b => b.disabled), 'answered: no second tap');
  assert.equal(panel.querySelector('[role="status"]').textContent, '1 copy(ies) left.');
  w.document.dispatchEvent(new w.CustomEvent('hub:founder-access', {detail: {allowed: false}}));
  assert.equal(panel.hidden, true); assert.equal(panel.querySelectorAll('li').length, 0);
  assert.doesNotMatch(source, /innerHTML/);
  dom.window.close();
  console.log('PASS founder finish pick: founder only, on request, game finishes, listed refused, one tap, text only');
})().catch(error => { console.error(error); process.exit(1); });
