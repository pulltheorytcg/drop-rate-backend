// Founders page: "English One Piece promos" (6 Dec 2026). Hidden until founder access; Check is the
// dry run (GET report); "Add to library" is enabled only after a check found printings to save, asks
// inside the card (never window.confirm) and posts {"confirm": "ADD_ONE_PIECE_ENGLISH_PROMOS"}. Text only.
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const source = fs.readFileSync(path.join(__dirname, '../../backend/app/static/founder-english-promos.js'), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));


(async () => {
  const dom = new JSDOM(`<div id="business-content"><section class="founder-control-groups"></section></div>`,
    {url: 'https://example.test/owner#founders', runScripts: 'outside-only'});
  const w = dom.window, calls = [];
  w.confirm = () => { throw new Error('window.confirm must not be used'); };
  w.eval(`var apiRequest = async (url, options = {}) => window.__api(url, options);`);
  let report = {mode: 'DRY_RUN', read: 375, punk_records_has: 345, to_save: 30, new: 30, changed: 0, unchanged: 0,
    new_numbers: ['P-096', 'P-155'], examples: ['P-096 <b>Luffy</b>']};
  w.__api = async (url, options) => {
    calls.push({url, method: options.method || 'GET', body: options.body});
    return url.endsWith('/apply') ? {mode: 'APPLIED', saved: 30, added: 30, after: {new_numbers: [], examples: []}} : report;
  };
  w.eval(source);
  assert.equal(w.document.querySelector('[aria-label="English One Piece promos"]'), null, 'nothing before founder access');
  w.document.dispatchEvent(new w.CustomEvent('hub:founder-access', {detail: {allowed: true}}));
  const panel = w.document.querySelector('[aria-label="English One Piece promos"]');
  assert.ok(panel && !panel.hidden);
  const [check, add, yes, cancel] = panel.querySelectorAll('button');
  const status = panel.querySelector('[role="status"]');
  const confirmBox = panel.querySelector('[aria-label="Confirm adding English promos"]');
  assert.equal(add.disabled, true, 'Add waits for a check');
  check.click(); await tick(); await tick();
  assert.deepEqual([calls[0].url, calls[0].method], ['/api/v1/founder/library/one-piece-english-promos/report', 'GET']);
  assert.equal(status.textContent, 'Read 375 promotion printing(s); Punk Records already has 345; 30 to save (30 new, 0 changed); 0 already up to date. Nothing has changed.');
  assert.equal(add.textContent, 'Add to library');
  const items = [...panel.querySelectorAll('li')].map(li => li.textContent);
  assert.deepEqual(items, ['New numbers: P-096, P-155', 'P-096 <b>Luffy</b>']);
  assert.equal(panel.querySelector('li b'), null, 'text, never HTML');
  add.click(); await tick();
  assert.equal(confirmBox.hidden, false);
  assert.match(confirmBox.textContent, /^Add 30 English promo printing\(s\) to the card library\? Library rows only; nothing is published\./);
  cancel.click(); await tick();
  assert.equal(calls.filter(c => c.method === 'POST').length, 0, 'cancel sends nothing');
  add.click(); await tick(); yes.click(); await tick(); await tick();
  const post = calls.find(c => c.method === 'POST');
  assert.equal(post.url, '/api/v1/founder/library/one-piece-english-promos/apply');
  assert.deepEqual(JSON.parse(post.body), {confirm: 'ADD_ONE_PIECE_ENGLISH_PROMOS'});
  assert.match(status.textContent, /^Added: 30 new printing\(s\), 30 saved\. Nothing was published\./);
  assert.equal(add.disabled, true, 'a new check is needed before adding again');
  // 8 Dec: a check where every printing is already saved (or kept from a stronger source) has nothing to add.
  report = {mode: 'DRY_RUN', read: 375, punk_records_has: 306, to_save: 0, new: 0, changed: 0, unchanged: 39,
    kept_stronger: 30, new_numbers: [], examples: []};
  check.click(); await tick(); await tick();
  assert.equal(status.textContent, 'Read 375 promotion printing(s); Punk Records already has 306; nothing to add; 39 already up to date; 30 kept from a stronger source. Nothing has changed.');
  assert.equal(add.disabled, true); assert.equal(add.textContent, 'Nothing to add');
  add.click(); await tick();
  assert.equal(confirmBox.hidden, true, 'nothing to confirm');
  w.document.dispatchEvent(new w.CustomEvent('hub:founder-access', {detail: {allowed: false}}));
  assert.equal(panel.hidden, true); assert.equal(panel.querySelectorAll('li').length, 0);
  assert.doesNotMatch(source, /innerHTML/);
  dom.window.close();
  console.log('PASS founder English One Piece promos: founder only, check, in-card confirm, add, text only');
})().catch(error => { console.error(error); process.exit(1); });
