// Founders page: "Needs a printing pick" (7 Dec 2026). Founder only, loads on request, text only.
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const source = fs.readFileSync(path.join(__dirname, '../../backend/app/static/founder-printing-pick.js'), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));

(async () => {
  const dom = new JSDOM(`<div id="business-content"><section class="founder-control-groups"></section></div>`,
    {url: 'https://example.test/owner#founders', runScripts: 'outside-only'});
  const w = dom.window, calls = [];
  w.eval(`var apiRequest = async (url, options = {}) => window.__api(url, options);`);
  w.__api = async url => {
    calls.push(url);
    return {mode: 'READ_ONLY', count: 1, items: [{name: 'Sanji <b>x</b>', card_number: 'OP06-119', set_name: 'PRB02 - One Piece Card the Best Vol. 2',
      language: 'Japanese', linked_printing: 'OP06-119', held: 5,
      printings: [{printing: 'OP06-119_p3', set_name: 'PRB-02'}, {printing: 'OP06-119_r1', set_name: 'PRB-02'}]},
      {name: 'Kid & Killer', card_number: 'EB01-003', set_name: 'Memorial Collection', language: 'English',
       reason: 'LISTED_KEEPS_PRINTING_CODE', linked_printing: 'EB01-003_p2', held: 1, printings: [], listed_on: ['Shopify']},
      {name: 'Son Goku : DA - FB07-010', card_number: 'FB07-010', set_name: 'Wish For Shenron', language: 'English',
       reason: 'POSSIBLE_DUPLICATE', linked_printing: '583007:FB07-010', held: 1, printings: []},
      {name: 'Shanks (Winner Pack 2026 Vol. 2)', card_number: 'P-104', set_name: 'One Piece Promotion Cards', language: 'English',
       reason: 'NO_PRINTING_LINK', held: 1, printings: [{printing: 'P-104', set_name: 'Promotion'}, {printing: 'P-104_p1', set_name: 'Promotion'}]}]};
  };
  w.eval(source);
  assert.equal(w.document.querySelector('[aria-label="Needs a printing pick"]'), null, 'nothing before founder access');
  w.document.dispatchEvent(new w.CustomEvent('hub:founder-access', {detail: {allowed: true}}));
  const panel = w.document.querySelector('[aria-label="Needs a printing pick"]');
  assert.ok(panel && !panel.hidden);
  assert.equal(calls.length, 0, 'loads only on request');
  panel.querySelector('button').click(); await tick(); await tick();
  assert.deepEqual(calls, ['/api/v1/founder/library/needs-printing-pick']);
  const items = [...panel.querySelectorAll('li')].map(li => li.textContent);
  assert.deepEqual(items, ['Sanji <b>x</b> OP06-119 · PRB02 - One Piece Card the Best Vol. 2 · Japanese: linked to OP06-119; 5 held. Choose from: OP06-119_p3 (PRB-02), OP06-119_r1 (PRB-02).',
    'Kid & Killer EB01-003 · Memorial Collection · English: listed on Shopify; still shows the printing code EB01-003_p2. 1 held. Pick its finish once the listing allows it.',
    "Son Goku : DA - FB07-010 FB07-010 · Wish For Shenron · English: possible duplicate catalogue card; its printing 583007:FB07-010 is already another card's. 1 held. Check before picking; cards are never merged here.",
    'Shanks (Winner Pack 2026 Vol. 2) P-104 · One Piece Promotion Cards · English: no printing link; 1 held. Choose from: P-104 (Promotion), P-104_p1 (Promotion).']);
  assert.equal(panel.querySelector('li b'), null, 'text, never HTML');
  assert.equal(panel.querySelector('[role="status"]').textContent, '1 card(s) need a printing pick.');
  w.document.dispatchEvent(new w.CustomEvent('hub:founder-access', {detail: {allowed: false}}));
  assert.equal(panel.hidden, true); assert.equal(panel.querySelectorAll('li').length, 0);
  assert.doesNotMatch(source, /innerHTML/);
  dom.window.close();
  console.log('PASS founder printing pick: founder only, on request, choices listed, text only');
})().catch(error => { console.error(error); process.exit(1); });
