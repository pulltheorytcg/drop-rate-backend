// Founders page: "Comic and manga prices (eBay asking)" (6 Dec 2026). Check is the dry run; "Look up
// next 10" is enabled only when editions are due and calls remain, asks inside the card and posts
// {"confirm": "RUN_BOOK_ASKING", "limit": 10}. Prices are labelled asking. Text only.
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const source = fs.readFileSync(path.join(__dirname, '../../backend/app/static/founder-book-asking.js'), 'utf8');
const tick = async (n = 3) => { for (let i = 0; i < n; i++) await new Promise(r => setImmediate(r)); };

(async () => {
  const dom = new JSDOM(`<div id="business-content"><section class="founder-control-groups"></section></div>`,
    {url: 'https://example.test/owner#founders', runScripts: 'outside-only'});
  const w = dom.window, calls = [];
  w.confirm = () => { throw new Error('window.confirm must not be used'); };
  w.eval(`var apiRequest = async (url, options = {}) => window.__api(url, options);`);
  w.__api = async (url, options) => {
    calls.push({url, method: options.method || 'GET', body: options.body ? JSON.parse(options.body) : null});
    return url.endsWith('/run')
      ? {mode: 'APPLIED', saved: 2, found: 1, stopped: null, calls_used_today: 12, daily_cap: 500, results: [
          {title: '<i>Berserk</i>', volume: '1', status: 'AVAILABLE', asking_median_minor: 1099, listings: 3},
          {title: 'Akira', volume: '2', status: 'NO_EXACT_LISTINGS'}]}
      : {mode: 'DRY_RUN', editions_with_isbn: 1200, in_stock: 4, due: 1200, due_in_stock: 4, calls_left_today: 500,
         editions_possible_today: 71, next: [{title: 'Berserk', volume: '1', in_stock: true}]};
  };
  w.eval(source);
  w.document.dispatchEvent(new w.CustomEvent('hub:founder-access', {detail: {allowed: true}}));
  const panel = w.document.querySelector('[aria-label="Comic and manga prices"]');
  const [check, run, yes, no] = panel.querySelectorAll('button');
  const status = panel.querySelector('[role="status"]');
  assert.equal(run.disabled, true);
  check.click(); await tick();
  assert.deepEqual([calls[0].url, calls[0].method], ['/api/v1/founder/book-asking/report', 'GET']);
  assert.match(status.textContent, /^1200 edition\(s\) can be looked up \(4 in stock\); 1200 due \(4 in stock\)\. 500 eBay calls left today, about 71 edition\(s\)\. Nothing has changed\./);
  assert.equal(panel.querySelector('li').textContent, 'Berserk · vol. 1 · in stock');
  run.click(); await tick();
  assert.match(panel.querySelector('[aria-label="Confirm looking up comic prices"]').textContent, /asking prices, not sold/);
  no.click(); await tick();
  assert.equal(calls.filter(c => c.method === 'POST').length, 0);
  run.click(); await tick(); yes.click(); await tick();
  assert.deepEqual(calls.at(-1).body, {confirm: 'RUN_BOOK_ASKING', limit: 10});
  const items = [...panel.querySelectorAll('li')].map(li => li.textContent);
  assert.deepEqual(items, ['<i>Berserk</i> · vol. 1 · £10.99 asking (3 listing(s))', 'Akira · vol. 2 · no exact listing']);
  assert.equal(panel.querySelector('li i'), null, 'text, never HTML');
  assert.match(status.textContent, /^Saved 2, 1 with a price\. eBay calls today: 12 of 500\./);
  assert.doesNotMatch(source, /innerHTML/);
  dom.window.close();
  console.log('PASS founder comic and manga asking prices: dry run, in-card confirm, run, asking labels, text only');
})().catch(error => { console.error(error); process.exit(1); });
