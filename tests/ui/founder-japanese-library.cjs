// Founders page: "Japanese One Piece printings" (6 Dec 2026). Hidden until founder access; Check is the
// dry run (GET report); "Add to library" is enabled only after a check found printings to save, asks
// inside the card (never window.confirm) and posts {"confirm": "ADD_ONE_PIECE_JAPANESE"}. Text only.
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const source = fs.readFileSync(path.join(__dirname, '../../backend/app/static/founder-japanese-library.js'), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));

const SETS = [{set: 'ブースターパック 決戦の刻【OP-16】 <b>x</b>', release_date: '2026-05-30', read: 155, punk_records_has: 0, to_save: 155, new: 155},
              {set: 'プロモーションカード', release_date: null, read: 482, punk_records_has: 470, to_save: 12, new: 12}];

(async () => {
  const dom = new JSDOM(`<div id="business-content"><section class="founder-control-groups"></section></div>`,
    {url: 'https://example.test/owner#founders', runScripts: 'outside-only'});
  const w = dom.window, calls = [];
  w.confirm = () => { throw new Error('window.confirm must not be used'); };
  w.eval(`var apiRequest = async (url, options = {}) => window.__api(url, options);`);
  w.__api = async (url, options) => {
    calls.push({url, method: options.method || 'GET', body: options.body});
    return url.endsWith('/apply') ? {mode: 'APPLIED', saved: 167, added: 167, after: {per_set: SETS}}
      : {mode: 'DRY_RUN', read: 637, series: 2, punk_records_has: 470, to_save: 167, new: 167, per_set: SETS};
  };
  w.eval(source);
  assert.equal(w.document.querySelector('[aria-label="Japanese One Piece printings"]'), null, 'nothing before founder access');
  w.document.dispatchEvent(new w.CustomEvent('hub:founder-access', {detail: {allowed: true}}));
  const panel = w.document.querySelector('[aria-label="Japanese One Piece printings"]');
  assert.ok(panel && !panel.hidden);
  const [check, add, yes, cancel] = panel.querySelectorAll('button');
  const status = panel.querySelector('[role="status"]');
  const confirmBox = panel.querySelector('[aria-label="Confirm adding Japanese printings"]');
  assert.equal(add.disabled, true, 'Add waits for a check');
  check.click(); await tick(); await tick();
  assert.deepEqual([calls[0].url, calls[0].method], ['/api/v1/founder/library/one-piece-japanese/report', 'GET']);
  assert.match(status.textContent, /^Read 637 printing\(s\) in 2 series; Punk Records already has 470; 167 to save, 167 new\. Nothing has changed\./);
  const rows = [...panel.querySelectorAll('tbody tr')].map(r => [...r.cells].map(c => c.textContent));
  assert.deepEqual(rows[1], ['プロモーションカード', '—', '482', '470', '12', '12']);
  assert.equal(panel.querySelector('tbody b'), null, 'text, never HTML');
  add.click(); await tick();
  assert.equal(confirmBox.hidden, false);
  assert.match(confirmBox.textContent, /^Add 167 Japanese printing\(s\) to the card library\? Library rows only; nothing is published\./);
  cancel.click(); await tick();
  assert.equal(calls.filter(c => c.method === 'POST').length, 0, 'cancel sends nothing');
  add.click(); await tick(); yes.click(); await tick(); await tick();
  const post = calls.find(c => c.method === 'POST');
  assert.equal(post.url, '/api/v1/founder/library/one-piece-japanese/apply');
  assert.deepEqual(JSON.parse(post.body), {confirm: 'ADD_ONE_PIECE_JAPANESE'});
  assert.match(status.textContent, /^Added: 167 new printing\(s\), 167 saved\. Nothing was published\./);
  assert.equal(add.disabled, true, 'a new check is needed before adding again');
  w.document.dispatchEvent(new w.CustomEvent('hub:founder-access', {detail: {allowed: false}}));
  assert.equal(panel.hidden, true); assert.equal(panel.querySelectorAll('tbody tr').length, 0);
  assert.doesNotMatch(source, /innerHTML/);
  dom.window.close();
  console.log('PASS founder Japanese One Piece printings: founder only, check, in-card confirm, add, text only');
})().catch(error => { console.error(error); process.exit(1); });
