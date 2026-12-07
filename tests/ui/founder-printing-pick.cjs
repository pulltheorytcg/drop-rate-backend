// Founders page: "Needs a printing pick" (7 Dec 2026). Founder only, loads on request, text only.
// A card with no printing link shows its candidate printings with pictures; one tap links one. A
// printing already another card's cannot be picked (a possible duplicate is never merged).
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
  w.__api = async (url, options) => {
    calls.push([url, options && options.body ? JSON.parse(options.body) : null]);
    if (url.endsWith('/printing-pick')) return {status: 'LINKED', catalogue_id: 'c3', printing: 'Punk Records:English:P-104'};
    return {mode: 'READ_ONLY', count: 4, items: [
      {name: 'Sanji <b>x</b>', card_number: 'OP06-119', set_name: 'PRB02 - One Piece Card the Best Vol. 2',
       language: 'Japanese', linked_printing: 'OP06-119', held: 5,
       printings: [{printing: 'OP06-119_p3', set_name: 'PRB-02'}, {printing: 'OP06-119_r1', set_name: 'PRB-02'}]},
      {name: 'Kid & Killer', card_number: 'EB01-003', set_name: 'Memorial Collection', language: 'English',
       reason: 'LISTED_KEEPS_PRINTING_CODE', linked_printing: 'EB01-003_p2', held: 1, printings: [], listed_on: ['Shopify']},
      {catalogue_id: 'c2', name: 'Son Goku : DA - FB07-010', card_number: 'FB07-010', set_name: 'Wish For Shenron', language: 'English',
       reason: 'POSSIBLE_DUPLICATE', linked_printing: '583007:FB07-010', held: 1,
       printings: [{printing: '583007:FB07-010', provider: 'Bandai Official', set_name: 'FB07', rarity: 'SR', image_url: 'https://img.example/a.png', taken: true}]},
      {catalogue_id: 'c3', name: 'Shanks (Winner Pack 2026 Vol. 2)', card_number: 'P-104', set_name: 'One Piece Promotion Cards', language: 'English',
       reason: 'NO_PRINTING_LINK', held: 1,
       printings: [{printing: 'P-104', provider: 'Punk Records', set_name: 'Promotion', rarity: 'P', image_url: 'https://img.example/b.png', taken: false},
                   {printing: 'P-104_p1', provider: 'Punk Records', set_name: 'Promotion', rarity: 'P', image_url: 'javascript:alert(1)', taken: false}]}]};
  };
  w.eval(source);
  assert.equal(w.document.querySelector('[aria-label="Needs a printing pick"]'), null, 'nothing before founder access');
  w.document.dispatchEvent(new w.CustomEvent('hub:founder-access', {detail: {allowed: true}}));
  const panel = w.document.querySelector('[aria-label="Needs a printing pick"]');
  assert.ok(panel && !panel.hidden);
  assert.equal(calls.length, 0, 'loads only on request');
  panel.querySelector('button').click(); await tick(); await tick();
  assert.deepEqual(calls.map(c => c[0]), ['/api/v1/founder/library/needs-printing-pick']);
  const texts = [...panel.querySelectorAll('.founder-pick-text')].map(p => p.textContent);
  assert.deepEqual(texts, ['Sanji <b>x</b> OP06-119 · PRB02 - One Piece Card the Best Vol. 2 · Japanese: linked to OP06-119; 5 held. Choose from: OP06-119_p3 (PRB-02), OP06-119_r1 (PRB-02).',
    'Kid & Killer EB01-003 · Memorial Collection · English: listed on Shopify; still shows the printing code EB01-003_p2. 1 held. Pick its finish once the listing allows it.',
    "Son Goku : DA - FB07-010 FB07-010 · Wish For Shenron · English: possible duplicate catalogue card; its printing 583007:FB07-010 is already another card's. 1 held. Check before picking; cards are never merged here.",
    'Shanks (Winner Pack 2026 Vol. 2) P-104 · One Piece Promotion Cards · English: no printing link; 1 held. Pick the printing:']);
  assert.equal(panel.querySelector('li b'), null, 'text, never HTML');
  const items = panel.querySelectorAll('li');
  // REVIEW and listed rows get no pick buttons here.
  assert.equal(items[0].querySelectorAll('button').length, 0);
  assert.equal(items[1].querySelectorAll('button').length, 0);
  // A printing already another card's is shown but cannot be picked.
  const taken = items[2].querySelector('.founder-pick-choice');
  assert.ok(taken.disabled && /already another card's/.test(taken.textContent));
  // Pictures: https only.
  const imgs = [...items[3].querySelectorAll('img')].map(i => i.getAttribute('src'));
  assert.deepEqual(imgs, ['https://img.example/b.png']);
  assert.equal(items[3].querySelectorAll('.founder-pick-picture.muted').length, 1, 'a non-https picture shows "No picture"');
  // One tap links that printing.
  items[3].querySelector('.founder-pick-choice').click(); await tick(); await tick();
  assert.deepEqual(calls[1], ['/api/v1/founder/library/printing-pick', {catalogue_id: 'c3', provider: 'Punk Records', provider_id: 'P-104'}]);
  assert.equal(items[3].querySelector('.founder-pick-result').textContent, 'Linked: P-104 · Promotion · P');
  assert.ok([...items[3].querySelectorAll('button')].every(b => b.disabled), 'answered: no second tap');
  assert.equal(panel.querySelector('[role="status"]').textContent, '4 card(s) need a printing pick.');
  w.document.dispatchEvent(new w.CustomEvent('hub:founder-access', {detail: {allowed: false}}));
  assert.equal(panel.hidden, true); assert.equal(panel.querySelectorAll('li').length, 0);
  assert.doesNotMatch(source, /innerHTML/);
  dom.window.close();
  console.log('PASS founder printing pick: founder only, on request, pictures, one-tap pick, taken printings refused, text only');
})().catch(error => { console.error(error); process.exit(1); });
