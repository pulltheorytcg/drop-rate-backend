// Founders page: "Whatnot: make synced listings buy-it-now" (6 Dec 2026). Check pages through the
// read-only scan; a SKU on two Auctions or already live is held back; Apply to 1 / Apply to all ask
// inside the card and post the ready ids in batches; a STOPPED result is named. Text only.
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const source = fs.readFileSync(path.join(__dirname, '../../backend/app/static/founder-whatnot-bin.js'), 'utf8');
const tick = async (n = 3) => { for (let i = 0; i < n; i++) await new Promise(r => setImmediate(r)); };

const PAGE1 = {rows: [
  {product_id: '1', state: 'READY', sku: 'INV-A', title: '<b>Nami</b>', price: '2.00 GBP', stock: 1},
  {product_id: '2', state: 'NOT_A_LIVE_SHOPIFY_SKU'},
  {product_id: '3', state: 'READY', sku: 'INV-D', title: 'Dup 1', price: '3.00 GBP', stock: 1}], next_cursor: 'c2'};
const PAGE2 = {rows: [
  {product_id: '4', state: 'READY', sku: 'INV-D', title: 'Dup 2', price: '3.00 GBP', stock: 1},
  {product_id: '5', state: 'READY', sku: 'INV-E', title: 'Zoro', price: '4.00 GBP', stock: 2},
  {product_id: '6', state: 'ALREADY_BUY_IT_NOW', sku: 'INV-F', title: 'Live', price: '1.00 GBP', stock: 1},
  {product_id: '7', state: 'READY', sku: 'INV-F', title: 'Twin of live', price: '1.00 GBP', stock: 1}], next_cursor: null};

(async () => {
  const dom = new JSDOM(`<div id="business-content"><section class="founder-control-groups"></section></div>`,
    {url: 'https://example.test/owner#founders', runScripts: 'outside-only'});
  const w = dom.window, calls = [];
  let stopAt = null;
  w.confirm = () => { throw new Error('window.confirm must not be used'); };
  w.eval(`var apiRequest = async (url, options = {}) => window.__api(url, options);`);
  w.__api = async (url, options) => {
    const body = options.body ? JSON.parse(options.body) : null;
    calls.push({url, method: options.method || 'GET', body});
    if (url.includes('/scan')) return url.includes('cursor=c2') ? PAGE2 : PAGE1;
    return {mode: 'APPLY', stopped: !!stopAt, results: body.product_ids.map(id => id === stopAt
      ? {product_id: id, status: 'STOPPED', reason: 'WHATNOT_REQUEST_REJECTED', status_code: 422, problem_type: 'field-not-editable'}
      : {product_id: id, status: 'BUY_IT_NOW_SET', sku: 'x', price: '1'})};
  };
  w.eval(source);
  w.document.dispatchEvent(new w.CustomEvent('hub:founder-access', {detail: {allowed: true}}));
  const panel = w.document.querySelector('[aria-label="Whatnot synced listings"]');
  const [check, one, all, yes, no] = panel.querySelectorAll('button');
  const status = panel.querySelector('[role="status"]');
  assert.ok(one.disabled && all.disabled, 'apply waits for a check');
  check.click(); await tick(6);
  assert.deepEqual(calls.map(c => c.url), ['/api/v1/founder/whatnot/synced-buy-it-now/scan',
    '/api/v1/founder/whatnot/synced-buy-it-now/scan?cursor=c2']);
  assert.match(status.textContent, /^Read 7 Whatnot product\(s\); 6 carry a SKU live on Shopify; 2 ready to become buy-it-now\. Nothing has changed\./);
  assert.match(panel.textContent, /Held back \(same SKU twice\): 3/);
  assert.equal(panel.querySelector('tbody b'), null, 'text, never HTML');
  one.click(); await tick();
  assert.match(panel.querySelector('[aria-label="Confirm making Whatnot listings buy-it-now"]').textContent, /^Set 1 listing to Buy It Now on Whatnot \(<b>Nami<\/b>, 2\.00 GBP\)\? It then still needs activating in Seller Hub\./);
  no.click(); await tick();
  assert.equal(calls.filter(c => c.method === 'POST').length, 0, 'cancel sends nothing');
  one.click(); await tick(); yes.click(); await tick(4);
  assert.deepEqual(calls.at(-1).body, {confirm: 'MAKE_BUY_IT_NOW', product_ids: ['1']});
  assert.match(status.textContent, /^1 listing\(s\) set to Buy It Now; activate them in Seller Hub's Inactive tab\. 0 skipped\./);
  stopAt = '5';
  all.click(); await tick();
  assert.match(panel.textContent, /Set 1 listing/);  // only the remaining ready one
  yes.click(); await tick(4);
  assert.match(status.textContent, /Stopped at product 5: WHATNOT_REQUEST_REJECTED \(422\) field-not-editable\./);
  assert.doesNotMatch(source, /innerHTML/);
  dom.window.close();
  console.log('PASS founder Whatnot synced buy-it-now: paged read-only check, held-back duplicates, in-card confirms, stop on refusal');
})().catch(error => { console.error(error); process.exit(1); });
