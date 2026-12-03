const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const base = path.join(__dirname, '../../backend/app/static');
const tick = async (n = 4) => { for (let i = 0; i < n; i++) await new Promise(resolve => setImmediate(resolve)); };

function fixture(ownerType) {
  const dom = new JSDOM(`<!doctype html><body class="owner-portal-page">
    <section id="owner-seller-checks" hidden><div id="owner-seller-checks-list"></div></section>
    <div id="host"></div></body>`, {url: 'https://example.test/owner', runScripts: 'outside-only'});
  const w = dom.window;
  const run = code => vm.runInContext(code, dom.getInternalVMContext());
  const calls = [];
  const responses = [];
  w.__record = (pathName, options) => {
    calls.push({path: pathName, method: options?.method || 'GET', body: options?.body ? JSON.parse(options.body) : null});
    const next = responses.shift();
    if (!next) return Promise.resolve({});
    return next.error ? Promise.reject(next.error) : Promise.resolve(next.data);
  };
  // Plan 16 account fixes: founder controls follow the server's founder test
  // (access.business_allowed from /api/v1/access/me), not the profile owner type.
  run(`var state = {profile: {owner_type: ${JSON.stringify(ownerType)}},
       access: {business_allowed: ${JSON.stringify(ownerType === 'FOUNDER')}}};
       async function apiRequest(path, options) { return window.__record(path, options); }`);
  run(fs.readFileSync(path.join(base, 'owner-quick-sell.js'), 'utf8'));
  w.prompt = () => null;
  return {dom, w, run, calls, responses, quick: w.DropRateQuickSell};
}

function httpError(status, detail, message = 'error') {
  const error = new Error(message);
  error.status = status;
  error.detail = detail;
  return error;
}

(async () => {
  let checks = 0;

  {
    const f = fixture('CONSIGNOR');
    const base = {id: 'a', name: 'Uta', version: 3, grouped_quantity: 1};
    assert.equal(f.quick.rowButton({...base, status: 'DRAFT', sale_intent: 'PERSONAL_COLLECTION'}).querySelector('button').textContent, 'Sell');
    assert.equal(f.quick.rowButton({...base, status: 'APPROVED', sale_intent: 'FOR_SALE'}).querySelector('button').textContent, 'Stop');
    assert.equal(f.quick.rowButton({...base, status: 'INSPECTION', sale_intent: 'FOR_SALE'}).querySelector('button').textContent, 'Stop');
    assert.equal(f.quick.rowButton({...base, status: 'SOLD', sale_intent: 'FOR_SALE'}), null);
    assert.equal(f.quick.rowButton({...base, status: 'DRAFT', sale_intent: 'PERSONAL_COLLECTION', grouped_quantity: 2}), null);
    assert.equal(f.quick.rowButton({...base, status: 'APPROVED', sale_intent: 'FOR_SALE', grouped_quantity: 3}), null, 'no Stop on grouped copies');
    f.dom.window.close(); checks++;
  }

  {
    const f = fixture('CONSIGNOR');
    const item = {id: 'a', name: 'Uta', version: 3, status: 'DRAFT', sale_intent: 'PERSONAL_COLLECTION',
      market_value_minor: 120, condition: 'Near Mint', grouped_quantity: 1};
    let changed = 0;
    f.w.document.addEventListener('owner-inventory-changed', () => changed++);
    const wrap = f.quick.rowButton(item);
    f.w.document.getElementById('host').append(wrap);
    f.responses.push({data: {state: 'LIVE', reasons: []}});
    wrap.querySelector('button').click();
    await tick();
    assert.deepEqual(f.calls[0], {path: '/api/v1/owner/inventory/a/sell', method: 'POST',
      body: {version: 3, store_price_minor: 120, condition: 'Near Mint', who_posts: 'SELF'}});
    const result = wrap.querySelector('.owner-quick-sell-result');
    assert.equal(result.hidden, false);
    assert.equal(result.querySelector('strong').textContent, 'On sale');
    assert.match(result.textContent, /eBay picks it up automatically/);
    assert.equal(changed, 1);
    f.dom.window.close(); checks++;
  }

  {
    // A stale version refetches the current one and retries exactly once.
    const f = fixture('CONSIGNOR');
    f.responses.push({error: httpError(409, 'changed')}, {data: {item: {version: 4}}}, {data: {state: 'CHECKING', reasons: ['Cards worth £50 or more are checked by Drop Rate before they go on sale.']}});
    const answer = await f.quick.sell({id: 'a', version: 3}, {store_price_minor: 6000});
    assert.equal(answer.state, 'CHECKING');
    assert.deepEqual(f.calls.map(call => [call.method, call.path, call.body?.version]), [
      ['POST', '/api/v1/owner/inventory/a/sell', 3],
      ['GET', '/api/v1/owner/inventory/a', undefined],
      ['POST', '/api/v1/owner/inventory/a/sell', 4],
    ]);
    const host = f.w.document.getElementById('host');
    f.quick.render(host, answer);
    assert.equal(host.querySelector('strong').textContent, 'Checking version');
    assert.match(host.textContent, /£50 or more/);
    f.dom.window.close(); checks++;
  }

  {
    // Server BLOCKED detail is shown as plain reasons; other errors stay readable.
    const f = fixture('CONSIGNOR');
    f.responses.push({error: httpError(422, {state: 'BLOCKED', reasons: ['Only Near Mint raw cards can be listed right now.']})});
    const blocked = await f.quick.sell({id: 'a', version: 3}, {store_price_minor: 150});
    const host = f.w.document.getElementById('host');
    f.quick.render(host, blocked);
    assert.equal(host.querySelector('strong').textContent, "Can't sell yet");
    assert.match(host.textContent, /Only Near Mint/);
    f.responses.push({error: new Error('Network connection lost')});
    const offline = await f.quick.sell({id: 'a', version: 3}, {store_price_minor: 150});
    assert.deepEqual(JSON.parse(JSON.stringify(offline)), {state: 'BLOCKED', reasons: ['Network connection lost']});
    f.dom.window.close(); checks++;
  }

  {
    const f = fixture('CONSIGNOR');
    const wrap = f.quick.rowButton({id: 'b', version: 7, status: 'APPROVED', sale_intent: 'FOR_SALE', grouped_quantity: 1});
    f.responses.push({data: {state: 'IN_COLLECTION'}});
    wrap.querySelector('button').click();
    await tick();
    assert.deepEqual(f.calls[0], {path: '/api/v1/owner/inventory/b/stop-selling', method: 'POST', body: {version: 7}});
    assert.equal(wrap.querySelector('.owner-quick-sell-result strong').textContent, 'In your collection');
    f.dom.window.close(); checks++;
  }

  {
    // No price known: the seller is asked; cancelling sends nothing.
    const f = fixture('CONSIGNOR');
    const wrap = f.quick.rowButton({id: 'c', version: 1, status: 'DRAFT', sale_intent: 'PERSONAL_COLLECTION', grouped_quantity: 1});
    wrap.querySelector('button').click();
    await tick();
    assert.equal(f.calls.length, 0);
    f.w.prompt = () => '2.50';
    wrap.querySelector('button').click();
    await tick();
    assert.equal(f.calls[0].body.store_price_minor, 250);
    f.dom.window.close(); checks++;
  }

  {
    // Sellers never see or request the founder check queue.
    const f = fixture('CONSIGNOR');
    await f.quick.refreshChecks();
    assert.equal(f.calls.length, 0);
    assert.equal(f.w.document.getElementById('owner-seller-checks').hidden, true);
    f.dom.window.close(); checks++;
  }

  {
    const f = fixture('FOUNDER');
    f.responses.push({data: {items: [
      {id: 'x', version: 2, name: 'Kaido', card_number: 'EB04-030', set_name: 'Egghead Crisis', language: 'Japanese',
       condition: 'Near Mint', seller_name: 'Seller A', store_price_minor: 6000, market_value_minor: 5800,
       who_posts: 'SELF', scan_decision: 'EXACT_CANDIDATE'},
      {id: 'y', version: 5, name: 'Uta', who_posts: 'DROP_RATE'},
    ]}});
    await f.quick.refreshChecks();
    const panel = f.w.document.getElementById('owner-seller-checks');
    assert.equal(panel.hidden, false);
    const rows = panel.querySelectorAll('.owner-seller-check');
    assert.equal(rows.length, 2);
    assert.match(rows[0].textContent, /Kaido · EB04-030/);
    assert.match(rows[0].textContent, /Seller: Seller A/);
    assert.match(rows[0].textContent, /£60\.00/);
    assert.equal(rows[1].querySelector('button').textContent, 'Arrived and correct');
    f.responses.push({data: {state: 'LIVE', reasons: []}});
    rows[0].querySelector('button').click();
    await tick();
    assert.deepEqual(f.calls[1], {path: '/api/v1/seller-checks/x/confirm', method: 'POST', body: {version: 2}});
    assert.equal(rows[0].querySelector('.owner-quick-sell-result strong').textContent, 'On sale');
    f.w.prompt = () => 'This is the alt art';
    f.responses.push({data: {state: 'IN_COLLECTION', reasons: ['This is the alt art']}});
    rows[1].querySelectorAll('button')[1].click();
    await tick();
    assert.deepEqual(f.calls[2], {path: '/api/v1/seller-checks/y/reject', method: 'POST', body: {version: 5, reason: 'This is the alt art'}});
    f.dom.window.close(); checks++;
  }

  {
    const f = fixture('FOUNDER');
    f.responses.push({data: {items: []}});
    await f.quick.refreshChecks();
    assert.equal(f.w.document.getElementById('owner-seller-checks').hidden, true, 'empty queue stays hidden');
    assert.equal(f.quick.poundsToMinor('£1,234.5'), 123450);
    assert.equal(f.quick.poundsToMinor('abc'), null);
    assert.equal(f.quick.poundsToMinor('0'), null);
    f.dom.window.close(); checks++;
  }

  // Plan 18 WP-B: the Sell button offers the value the tile shows, guide
  // estimates included, instead of asking the seller to type a price.
  {
    const f = fixture('CONSIGNOR');
    assert.equal(f.quick.priceFromValues({}), null);
    f.w.DropRateReferenceValue = {marketMinor: item => item.shown ?? null};
    assert.equal(f.quick.priceFromValues({shown: 177}), 177);
    assert.equal(f.quick.priceFromValues({shown: 99}), null, 'Below the one pound minimum is not offered');
    assert.equal(f.quick.priceFromValues({shown: 177, store_price_minor: 200}), 200, 'A saved price wins');
    assert.equal(f.quick.priceFromValues({shown: 177, market_value_minor: 150}), 150);
    let prompted = 0; f.w.prompt = () => { prompted++; return null; };
    const row = f.quick.rowButton({id: 'guide-1', version: 2, status: 'DRAFT', sale_intent: 'PERSONAL_COLLECTION',
      name: 'Guide card', condition: 'Near Mint', shown: 177});
    f.w.document.getElementById('host').append(row);
    f.responses.push({data: {state: 'LIVE', item: {}}});
    row.querySelector('button').click(); await tick();
    const sent = f.calls.find(call => call.method === 'POST');
    assert.equal(prompted, 0); assert.equal(sent.body.store_price_minor, 177);
    checks++;
  }

  // 3 Dec 2026 video review: Sell says whether the card is really on sale,
  // shows the price, keeps the answer when the collection redraws, and asks
  // before using a saved price far from today's value.
  {
    const f = fixture('CONSIGNOR');
    const host = f.w.document.getElementById('host');
    f.quick.render(host, {state: 'QUEUED', retrying: false, item: {store_price_minor: 521},
      reasons: ['Not on sale yet: this copy used to share a Shopify listing with other copies of the same card.']});
    assert.equal(host.querySelector('strong').textContent, 'Approved, but not on sale yet');
    assert.match(host.className, /is-warning/);
    assert.match(host.textContent, /used to share a Shopify listing/);
    assert.match(host.textContent, /Selling price £5\.21\./);
    f.quick.render(host, {state: 'QUEUED', retrying: true, item: {store_price_minor: 813}, reasons: []});
    assert.equal(host.querySelector('strong').textContent, 'Approved · listing shortly');
    f.quick.render(host, {state: 'BLOCKED', item: {store_price_minor: 813}, reasons: ['No']});
    assert.doesNotMatch(host.textContent, /Selling price/, 'no price line when nothing was put on sale');
    f.dom.window.close(); checks++;
  }

  {
    const f = fixture('CONSIGNOR');
    const item = {id: 'luffy', name: 'Monkey.D.Luffy', version: 66, status: 'APPROVED', sale_intent: 'PERSONAL_COLLECTION',
      store_price_minor: 521, market_value_minor: 1066, condition: 'Near Mint', grouped_quantity: 1};
    const asked = [];
    f.w.prompt = (message, value) => { asked.push([message, value]); return null; };
    let row = f.quick.rowButton(item);
    row.querySelector('button').click(); await tick();
    assert.equal(f.calls.length, 0, 'cancelling the price question sends nothing');
    assert.match(asked[0][0], /saved price is £5\.21.*today's value is about £10\.66/);
    assert.equal(asked[0][1], '5.21');
    f.w.prompt = () => '10.50';
    f.responses.push({data: {state: 'QUEUED', retrying: false, item: {store_price_minor: 1050, version: 67}, reasons: ['Not on sale yet.']}});
    row.querySelector('button').click(); await tick();
    assert.equal(f.calls[0].body.store_price_minor, 1050);
    // The collection redraws: the new row still shows what happened.
    row = f.quick.rowButton({...item, version: 67, sale_intent: 'FOR_SALE'});
    const result = row.querySelector('.owner-quick-sell-result');
    assert.equal(result.hidden, false);
    assert.equal(result.querySelector('strong').textContent, 'Approved, but not on sale yet');
    assert.equal(row.querySelector('button').textContent, 'Stop');
    // A saved price close to today's value is used without asking.
    assert.equal(f.quick.stalePrice({store_price_minor: 1000, market_value_minor: 1100}, 1000), false);
    assert.equal(f.quick.stalePrice({store_price_minor: 521, market_value_minor: 1066}, 521), true);
    assert.equal(f.quick.stalePrice({store_price_minor: 813}, 813), false, 'no value known: nothing to compare');
    f.dom.window.close(); checks++;
  }

  console.log(`Owner quick sell: ${checks} Sell/Stop, retry, plain-reason, price prompt and founder check-queue groups passed.`);
})().catch(error => { console.error(error); process.exitCode = 1; });
