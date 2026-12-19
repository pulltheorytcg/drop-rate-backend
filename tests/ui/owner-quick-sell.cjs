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
  const fixed = {};
  w.__record = (pathName, options) => {
    calls.push({path: pathName, method: options?.method || 'GET', body: options?.body ? JSON.parse(options.body) : null});
    // A fixed answer for one path (never taken from the queue), e.g. the read-only picture check.
    const fixedAnswer = fixed[pathName];
    if (fixedAnswer) return fixedAnswer.error ? Promise.reject(fixedAnswer.error) : Promise.resolve(fixedAnswer.data);
    const next = responses.shift();
    if (!next) return Promise.resolve({});
    if (next.wait) return next.wait;
    return next.error ? Promise.reject(next.error) : Promise.resolve(next.data);
  };
  // Plan 16 account fixes: founder controls follow the server's founder test
  // (access.business_allowed from /api/v1/access/me), not the profile owner type.
  run(`var state = {profile: {owner_type: ${JSON.stringify(ownerType)}},
       access: {business_allowed: ${JSON.stringify(ownerType === 'FOUNDER')}}};
       async function apiRequest(path, options) { return window.__record(path, options); }`);
  run(fs.readFileSync(path.join(base, 'owner-quick-sell.js'), 'utf8'));
  w.prompt = () => null;
  return {dom, w, run, calls, responses, fixed, quick: w.DropRateQuickSell};
}

function httpError(status, detail, message = 'error') {
  const error = new Error(message);
  error.status = status;
  error.detail = detail;
  return error;
}

const sheetOf = f => f.w.document.querySelector('.owner-sell-sheet');
const press = async (f, label) => {
  const control = [...sheetOf(f).querySelectorAll('button')].find(b => b.textContent === label);
  assert.ok(control, `sheet button ${label}`);
  control.click();
  await tick(6);
};
const line = f => sheetOf(f).querySelector('.owner-quick-sell-result');

(async () => {
  let checks = 0;

  {
    const f = fixture('CONSIGNOR');
    const base = {id: 'a', name: 'Uta', version: 3, grouped_quantity: 1};
    assert.equal(f.quick.rowButton({...base, status: 'DRAFT', sale_intent: 'PERSONAL_COLLECTION'}).querySelector('button').textContent, 'Sell');
    assert.equal(f.quick.rowButton({...base, status: 'APPROVED', sale_intent: 'FOR_SALE'}).querySelector('button').textContent, 'On sale');
    assert.equal(f.quick.rowButton({...base, status: 'INSPECTION', sale_intent: 'FOR_SALE'}).querySelector('button').textContent, 'On sale');
    assert.equal(f.quick.rowButton({...base, status: 'SOLD', sale_intent: 'FOR_SALE'}), null);
    // 14 Dec 2026: a grouped row gets Sell while at least one of its copies is not on sale.
    const free = {id: 'm1', status: 'DRAFT', sale_intent: 'PERSONAL_COLLECTION', version: 1};
    const live = {id: 'm2', status: 'APPROVED', sale_intent: 'FOR_SALE', version: 1};
    const groupOf = (...members) => ({...base, ...members[0], product_type: 'CARD', grouped_quantity: members.length, group_members: members});
    assert.equal(f.quick.rowButton(groupOf(free, {...free, id: 'm3'})).querySelector('button').textContent, 'Sell');
    assert.equal(f.quick.rowButton(groupOf(live, free)).querySelector('button').textContent, 'Sell', 'some copies on sale, one not');
    assert.equal(f.quick.rowButton(groupOf(live, {...live, id: 'm4'})), null, 'every copy already on sale: nothing to sell');
    assert.equal(f.quick.rowButton(groupOf({...free, status: 'SOLD'}, {...free, id: 'm5', status: 'RESERVED'})), null);
    assert.equal(f.quick.rowButton({...groupOf(free, {...free, id: 'm6'}), product_type: 'SEALED'}), null, 'single cards only');
    assert.equal(f.quick.rowButton({...base, status: 'DRAFT', sale_intent: 'PERSONAL_COLLECTION', grouped_quantity: 2}), null, 'no copies known: no button');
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
    wrap.querySelector('button').click();
    await tick();
    assert.equal(f.calls.filter(call => call.method !== 'GET').length, 0, 'opening the sheet saves nothing');
    assert.equal(sheetOf(f).querySelector('[data-sell-price]').value, '1.20');
    assert.match(sheetOf(f).textContent, /In collection\./);
    f.responses.push({data: {state: 'LIVE', reasons: [], item: {store_price_minor: 120, version: 4, status: 'APPROVED', sale_intent: 'FOR_SALE'}}});
    await press(f, 'List it');
    const sent = f.calls.find(call => call.method === 'POST');
    assert.deepEqual(sent, {path: '/api/v1/owner/inventory/a/sell', method: 'POST',
      body: {version: 3, store_price_minor: 120, condition: 'Near Mint', who_posts: 'SELF'}});
    assert.equal(line(f).textContent, 'On sale at £1.20.');
    assert.equal(wrap.querySelector('.owner-quick-sell-result').textContent, 'On sale at £1.20.');
    assert.doesNotMatch(sheetOf(f).textContent, /eBay picks it up/, 'never claims eBay while it is off');
    // The same sheet now offers Change price and Stop selling.
    assert.deepEqual([...sheetOf(f).querySelectorAll('.owner-sell-sheet-actions button')].map(b => b.textContent),
      ['Change price', 'Stop selling']);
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
    assert.equal(host.querySelector('strong').textContent, 'Not on sale yet: Drop Rate is checking it');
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
    assert.equal(host.querySelector('strong').textContent, 'Not on sale yet');
    assert.match(host.textContent, /Only Near Mint/);
    f.responses.push({error: new Error('Network connection lost')});
    const offline = await f.quick.sell({id: 'a', version: 3}, {store_price_minor: 150});
    assert.deepEqual(JSON.parse(JSON.stringify(offline)), {state: 'BLOCKED', reasons: ['Network connection lost']});
    f.dom.window.close(); checks++;
  }

  {
    const f = fixture('CONSIGNOR');
    const wrap = f.quick.rowButton({id: 'b', version: 7, status: 'APPROVED', sale_intent: 'FOR_SALE', grouped_quantity: 1, store_price_minor: 300});
    wrap.querySelector('button').click();
    await tick();
    assert.match(sheetOf(f).querySelector('.owner-sell-sheet-status').textContent, /On sale at £3\.00/);
    f.responses.push({data: {state: 'IN_COLLECTION'}});
    await press(f, 'Stop selling');
    assert.deepEqual(f.calls.find(call => call.method === 'POST'), {path: '/api/v1/owner/inventory/b/stop-selling', method: 'POST', body: {version: 7}});
    assert.equal(line(f).textContent, 'Taken off sale. It stays in your collection.');
    assert.deepEqual([...sheetOf(f).querySelectorAll('.owner-sell-sheet-actions button')].map(b => b.textContent), ['List it']);
    f.dom.window.close(); checks++;
  }

  {
    // No price known: the sheet says there is no guide value; List it with
    // no price sends nothing and says what to do.
    const f = fixture('CONSIGNOR');
    const wrap = f.quick.rowButton({id: 'c', version: 1, status: 'DRAFT', sale_intent: 'PERSONAL_COLLECTION', grouped_quantity: 1});
    wrap.querySelector('button').click();
    await tick();
    assert.match(sheetOf(f).textContent, /There is no value for this card yet\. Enter your price/);
    await press(f, 'List it');
    assert.equal(f.calls.filter(call => call.method === 'POST').length, 0);
    assert.equal(line(f).textContent, 'Not on sale yet: enter a price of at least £1.');
    sheetOf(f).querySelector('[data-sell-price]').value = '2.50';
    f.responses.push({data: {state: 'BLOCKED', reasons: ['Only Near Mint raw cards can be listed right now.']}});
    await press(f, 'List it');
    assert.equal(f.calls.find(call => call.method === 'POST').body.store_price_minor, 250);
    assert.equal(line(f).textContent, 'Not on sale yet: Only Near Mint raw cards can be listed right now.');
    assert.equal(sheetOf(f).querySelector('[data-sell-languages]').hidden, true, 'no language question unless the server asks');
    f.dom.window.close(); checks++;
  }

  // 14 Dec 2026: a card with no language recorded is asked for it on the sheet; one tap carries the sale on.
  const needsLanguage = () => ({error: httpError(422, {state: 'BLOCKED', reasons: ['Which language?'], needs: 'language',
    languages: ['English', 'Japanese', 'Korean']})});
  const chips = f => [...sheetOf(f).querySelectorAll('[data-sell-languages] button')];
  const noLanguage = {id: 'n', name: 'Nami', version: 5, status: 'DRAFT', sale_intent: 'PERSONAL_COLLECTION',
    market_value_minor: 250, condition: 'Near Mint', language: null, grouped_quantity: 1};
  const posts = f => f.calls.filter(call => call.method === 'POST');

  {
    const f = fixture('CONSIGNOR');
    let changed = 0;
    f.w.document.addEventListener('owner-inventory-changed', () => changed++);
    f.quick.openSheet(noLanguage); await tick();
    assert.equal(chips(f).length, 0, 'nothing is asked before the seller presses List it');
    f.responses.push(needsLanguage());
    await press(f, 'List it');
    assert.deepEqual(chips(f).map(chip => chip.textContent), ['English', 'Japanese', 'Korean'], "the server's choices, in its order");
    assert.equal(sheetOf(f).querySelector('[data-sell-languages]').getAttribute('aria-label'), 'Which language?');
    assert.match(sheetOf(f).querySelector('.owner-sell-sheet-chips-label').textContent, /^Which language\?$/);
    assert.equal(line(f).textContent, 'Which language is this card? Tap one and it goes on sale at £2.50.');
    assert.doesNotMatch(line(f).textContent, /Not on sale yet|Add the card/, 'a question, not a refusal');
    assert.equal(changed, 0, 'asking changes nothing');
    assert.equal(posts(f)[0].body.language, undefined);
    // One tap: the same sale again, with the language.
    f.responses.push({data: {state: 'LIVE', reasons: [], item: {store_price_minor: 250, version: 6, status: 'APPROVED', sale_intent: 'FOR_SALE'}}});
    chips(f).find(chip => chip.textContent === 'Japanese').click();
    await tick(6);
    assert.deepEqual(posts(f)[1], {path: '/api/v1/owner/inventory/n/sell', method: 'POST',
      body: {version: 5, store_price_minor: 250, condition: 'Near Mint', who_posts: 'SELF', language: 'Japanese'}});
    assert.equal(line(f).textContent, 'On sale at £2.50.');
    assert.equal(sheetOf(f).querySelector('[data-sell-languages]').hidden, true);
    assert.equal(chips(f).length, 0);
    assert.equal(changed, 1);
    f.dom.window.close(); checks++;
  }

  {
    // Korean: said plainly, nothing listed, the card stays in the collection; another language can still be tapped.
    const f = fixture('CONSIGNOR');
    let changed = 0;
    f.w.document.addEventListener('owner-inventory-changed', () => changed++);
    f.quick.openSheet(noLanguage); await tick();
    f.responses.push(needsLanguage());
    await press(f, 'List it');
    f.responses.push({error: httpError(409, 'Korean cards can be kept in your collection but not sold on Drop Rate yet',
      'Korean cards can be kept in your collection but not sold on Drop Rate yet')}, {data: {item: {version: 5}}});
    chips(f).find(chip => chip.textContent === 'Korean').click();
    await tick(8);
    assert.equal(posts(f)[1].body.language, 'Korean', 'the server decides; the sheet only asks');
    assert.equal(posts(f).length, 2, 'an unchanged version is not sent again');
    assert.equal(line(f).textContent, 'In collection. Korean cards can be kept but not sold.');
    assert.match(sheetOf(f).querySelector('.owner-sell-sheet-status').textContent, /^In collection\.$/);
    assert.equal(changed, 0);
    assert.deepEqual(chips(f).map(chip => [chip.textContent, chip.getAttribute('aria-pressed')]),
      [['English', 'false'], ['Japanese', 'false'], ['Korean', 'true']]);
    assert.ok([...sheetOf(f).querySelectorAll('.owner-sell-sheet-actions button')].some(b => b.textContent === 'List it'), 'still not on sale');
    f.dom.window.close(); checks++;
  }

  {
    // Pressing a language twice sends one sale: the chips and List it are off while the first is answered.
    const f = fixture('CONSIGNOR');
    f.quick.openSheet(noLanguage); await tick();
    f.responses.push(needsLanguage());
    await press(f, 'List it');
    let release;
    f.responses.push({wait: new Promise(resolve => { release = resolve; })});
    const english = chips(f).find(chip => chip.textContent === 'English');
    english.click(); await tick(2);
    assert.ok(chips(f).every(chip => chip.disabled), 'chips are off while the sale is being answered');
    english.click(); chips(f)[1].click();
    [...sheetOf(f).querySelectorAll('.owner-sell-sheet-actions button')].forEach(b => b.click());
    await tick(4);
    assert.equal(posts(f).length, 2, 'one question, one sale');
    release({state: 'LIVE', reasons: [], item: {store_price_minor: 250, version: 6, status: 'APPROVED', sale_intent: 'FOR_SALE'}});
    await tick(6);
    assert.equal(line(f).textContent, 'On sale at £2.50.');
    assert.equal(posts(f).length, 2);
    f.dom.window.close(); checks++;
  }

  {
    // The 25% price check stays in front of the question, and is not asked again for the language tap.
    const f = fixture('CONSIGNOR');
    f.quick.openSheet(noLanguage); await tick();
    sheetOf(f).querySelector('[data-sell-price]').value = '9.00';
    await press(f, 'List it');
    assert.equal(posts(f).length, 0);
    assert.match(sheetOf(f).querySelector('.owner-sell-sheet-confirm').textContent, /£9\.00 is far from today's value of about £2\.50/);
    f.responses.push(needsLanguage());
    await press(f, 'List it');
    f.responses.push({data: {state: 'LIVE', reasons: [], item: {store_price_minor: 900, version: 6, status: 'APPROVED', sale_intent: 'FOR_SALE'}}});
    chips(f)[0].click(); await tick(6);
    assert.deepEqual(posts(f).map(call => [call.body.store_price_minor, call.body.language]), [[900, undefined], [900, 'English']]);
    assert.equal(line(f).textContent, 'On sale at £9.00.');
    f.dom.window.close(); checks++;
  }

  {
    // Lead review: the price is changed after the chips appear, so the language tap is followed by the far-price
    // "tap again". The next press carries the chosen language; the chips are not asked a second time.
    const f = fixture('CONSIGNOR');
    f.quick.openSheet(noLanguage); await tick();
    f.responses.push(needsLanguage());
    await press(f, 'List it');
    const priceBox = sheetOf(f).querySelector('[data-sell-price]');
    priceBox.value = '9.00';
    priceBox.dispatchEvent(new f.w.Event('input'));
    chips(f).find(chip => chip.textContent === 'Japanese').click(); await tick(6);
    assert.equal(posts(f).length, 1, 'the far price is confirmed before anything is sent');
    assert.match(sheetOf(f).querySelector('.owner-sell-sheet-confirm').textContent, /£9\.00 is far from today's value/);
    assert.equal(chips(f).find(chip => chip.textContent === 'Japanese').getAttribute('aria-pressed'), 'true', 'the choice stays shown');
    f.responses.push({data: {state: 'LIVE', reasons: [], item: {store_price_minor: 900, version: 6, status: 'APPROVED', sale_intent: 'FOR_SALE'}}});
    await press(f, 'List it');
    assert.deepEqual(posts(f).map(call => [call.body.store_price_minor, call.body.language]), [[250, undefined], [900, 'Japanese']]);
    assert.equal(line(f).textContent, 'On sale at £9.00.');
    assert.equal(chips(f).length, 0);
    f.dom.window.close(); checks++;
  }

  {
    // Someone else's card (or one that has gone): the plain refusal, nothing on sale; a stale version retries with the language.
    const f = fixture('CONSIGNOR');
    f.quick.openSheet(noLanguage); await tick();
    f.responses.push(needsLanguage());
    await press(f, 'List it');
    f.responses.push({error: httpError(404, 'Inventory item not found', 'Inventory item not found')});
    chips(f)[0].click(); await tick(6);
    assert.equal(line(f).textContent, 'Not on sale yet: Inventory item not found');
    assert.match(sheetOf(f).querySelector('.owner-sell-sheet-status').textContent, /^In collection\.$/);
    f.responses.push({error: httpError(409, 'This card changed. Refresh and try again.')}, {data: {item: {version: 6}}},
      {data: {state: 'LIVE', reasons: [], item: {store_price_minor: 250, version: 7, status: 'APPROVED', sale_intent: 'FOR_SALE'}}});
    chips(f)[1].click(); await tick(8);
    assert.deepEqual(posts(f).slice(-2).map(call => [call.body.version, call.body.language]), [[5, 'Japanese'], [6, 'Japanese']]);
    assert.equal(line(f).textContent, 'On sale at £2.50.');
    f.dom.window.close(); checks++;
  }

  {
    // Phone first: the chips are at least 44 px and the row wraps.
    const css = fs.readFileSync(path.join(base, 'owner-quick-sell.css'), 'utf8');
    assert.match(css, /\.owner-sell-sheet-chips\{[^}]*flex-wrap:wrap/);
    assert.match(css, /\.owner-sell-sheet-chips \.owner-sell-sheet-chip\{[^}]*min-height:44px;min-width:44px/);
    assert.match(css, /\.owner-sell-sheet-chips\[hidden\]\{display:none\}/);
    checks++;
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
    row.querySelector('button').click(); await tick();
    assert.match(sheetOf(f).textContent, /Today's value: about £1\.77/);
    f.responses.push({data: {state: 'LIVE', item: {}}});
    await press(f, 'List it');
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
    assert.equal(host.querySelector('strong').textContent, 'Not on sale yet: the shop could not list it');
    assert.match(host.className, /is-warning/);
    assert.match(host.textContent, /used to share a Shopify listing/);
    assert.match(host.textContent, /Selling price £5\.21\./);
    f.quick.render(host, {state: 'QUEUED', retrying: true, item: {store_price_minor: 813}, reasons: []});
    assert.equal(host.querySelector('strong').textContent, 'Not on sale yet: it is being listed');
    // Cut list 14 Dec 2026, item 3: every answer's heading starts with one of the three words or "Not on sale yet".
    for (const state of ['LIVE', 'QUEUED', 'NOT_LISTED', 'CHECKING', 'SEND_TO_DROP_RATE', 'BLOCKED', 'IN_COLLECTION', 'SOMETHING_NEW']) {
      f.quick.render(host, {state, retrying: state !== 'NOT_LISTED', item: {store_price_minor: 813}, reasons: []});
      assert.match(host.querySelector('strong').textContent, /^(On sale|In collection|Not on sale yet(: [a-zD].+)?)$/, state);
    }
    f.quick.render(host, {state: 'BLOCKED', item: {store_price_minor: 813}, reasons: ['No']});
    assert.doesNotMatch(host.textContent, /Selling price/, 'no price line when nothing was put on sale');
    f.dom.window.close(); checks++;
  }

  {
    const f = fixture('CONSIGNOR');
    const item = {id: 'luffy', name: 'Monkey.D.Luffy', version: 66, status: 'APPROVED', sale_intent: 'PERSONAL_COLLECTION',
      store_price_minor: 521, market_value_minor: 1066, condition: 'Near Mint', grouped_quantity: 1};
    let row = f.quick.rowButton(item);
    row.querySelector('button').click(); await tick();
    assert.equal(sheetOf(f).querySelector('[data-sell-price]').value, '5.21');
    await press(f, 'List it');
    assert.equal(f.calls.filter(call => call.method === 'POST').length, 0, 'a price far from today asks first');
    const confirm = sheetOf(f).querySelector('.owner-sell-sheet-confirm');
    assert.equal(confirm.hidden, false);
    assert.match(confirm.textContent, /£5\.21 is far from today's value of about £10\.66/);
    sheetOf(f).querySelector('[data-sell-price]').value = '10.50';
    sheetOf(f).querySelector('[data-sell-price]').dispatchEvent(new f.w.Event('input'));
    assert.equal(confirm.hidden, true, 'changing the price clears the question');
    f.responses.push({data: {state: 'QUEUED', retrying: false, item: {store_price_minor: 1050, version: 67}, reasons: ['Not on sale yet: this copy used to share a Shopify listing.']}});
    await press(f, 'List it');
    assert.equal(f.calls.find(call => call.method === 'POST').body.store_price_minor, 1050);
    assert.equal(line(f).textContent, 'Not on sale yet: this copy used to share a Shopify listing. Try List it again in a few minutes; if it keeps happening, tell Drop Rate.');
    // The collection redraws: the new row still shows what happened.
    row = f.quick.rowButton({...item, version: 67, sale_intent: 'FOR_SALE'});
    const result = row.querySelector('.owner-quick-sell-result');
    assert.equal(result.hidden, false);
    assert.match(result.textContent, /^Not on sale yet: this copy used to share/);
    assert.equal(row.querySelector('button').textContent, 'On sale');
    // Keeping a far price takes a second tap on the same price.
    const g = fixture('CONSIGNOR');
    g.quick.openSheet(item); await tick();
    await press(g, 'List it');
    assert.equal(g.calls.filter(call => call.method === 'POST').length, 0);
    g.responses.push({data: {state: 'LIVE', item: {store_price_minor: 521}}});
    await press(g, 'List it');
    assert.equal(g.calls.find(call => call.method === 'POST').body.store_price_minor, 521);
    assert.equal(line(g).textContent, 'On sale at £5.21.');
    g.dom.window.close();
    // A saved price close to today's value is used without asking.
    assert.equal(f.quick.stalePrice({store_price_minor: 1000, market_value_minor: 1100}, 1000), false);
    assert.equal(f.quick.stalePrice({store_price_minor: 521, market_value_minor: 1066}, 521), true);
    assert.equal(f.quick.stalePrice({store_price_minor: 813}, 813), false, 'no value known: nothing to compare');
    f.dom.window.close(); checks++;
  }


  // Where it lists: Shopify, eBay "not available yet" while publishing is off.
  // Whatnot never says "Lists now" (Sell never uses the direct Whatnot API): only
  // when Whatnot's Shopify sales channel is set up, "Sent with Shopify · live once activated".
  for (const [channels, expected] of [
    [[{code: 'EBAY', connected: true, sync_enabled: false}, {code: 'WHATNOT', connected: false, sync_enabled: false}],
      [['Shopify', 'Lists now'], ['eBay', 'Not available yet']]],
    [[{code: 'EBAY', connected: false}, {code: 'WHATNOT', connected: true, sync_enabled: false}],
      [['Shopify', 'Lists now'], ['eBay', 'Not available yet']]],
    [[{code: 'EBAY', connected: false}, {code: 'WHATNOT', connected: true, sync_enabled: true}],
      [['Shopify', 'Lists now'], ['eBay', 'Not available yet']]],
    [[{code: 'EBAY', connected: false}, {code: 'WHATNOT', connected: false, via_shopify_sales_channel: true}],
      [['Shopify', 'Lists now'], ['eBay', 'Not available yet'], ['Whatnot', 'Sent with Shopify · live once activated']]],
  ]) {
    const f = fixture('CONSIGNOR');
    f.responses.push({data: {channels}});
    f.quick.openSheet({id: 'w', version: 1, status: 'DRAFT', sale_intent: 'PERSONAL_COLLECTION', name: 'Nami'});
    await tick(6);
    assert.equal(f.calls[0].path, '/api/v1/owner/channels?limit=1&offset=0');
    assert.deepEqual([...sheetOf(f).querySelectorAll('.owner-sell-sheet-where li')]
      .map(li => [li.querySelector('strong').textContent, li.querySelector('span').textContent]), expected);
    assert.equal(sheetOf(f).querySelector('h2').textContent, 'Sell Nami');
    assert.match(sheetOf(f).textContent, /Condition: Near Mint/);
    f.dom.window.close(); checks++;
  }

  // Change price on the same sheet; a refused change says why.
  {
    const f = fixture('CONSIGNOR');
    f.run("state.ownerChannelSummaries = [{code: 'EBAY', connected: false}];");
    const item = {id: 'p', version: 9, status: 'APPROVED', sale_intent: 'FOR_SALE', store_price_minor: 1000, market_value_minor: 1050, name: 'Zoro'};
    f.quick.openSheet(item); await tick();
    assert.equal(f.calls.length, 0, 'the hub channel snapshot is reused');
    assert.equal(sheetOf(f).querySelector('[data-sell-price]').value, '10.00');
    sheetOf(f).querySelector('[data-sell-price]').value = '11.00';
    f.responses.push({data: {item: {id: 'p', version: 10, status: 'APPROVED', sale_intent: 'FOR_SALE', store_price_minor: 1100}}});
    await press(f, 'Change price');
    assert.deepEqual(f.calls[0], {path: '/api/v1/owner/inventory/p/selling-price', method: 'PATCH', body: {version: 9, store_price_minor: 1100}});
    assert.equal(line(f).textContent, 'On sale at £11.00.');
    assert.match(sheetOf(f).querySelector('.owner-sell-sheet-status').textContent, /On sale at £11\.00/);
    sheetOf(f).querySelector('[data-sell-price]').value = '12.00';
    f.responses.push({error: httpError(409, 'Cards priced at £50 or more are checked by Drop Rate first. Stop selling this card, then sell it again at the new price.')});
    await press(f, 'Change price');
    assert.equal(f.calls[1].body.version, 10, 'the next change uses the new version');
    assert.equal(f.calls[2].method, 'GET', 'a 409 re-reads the version once');
    assert.match(line(f).textContent, /^Price not changed: Cards priced at £50 or more/);
    // One sheet at a time.
    f.quick.openSheet(item); await tick();
    assert.equal(f.w.document.querySelectorAll('.owner-sell-sheet').length, 1);
    f.quick.closeSheet();
    assert.equal(f.w.document.querySelectorAll('.owner-sell-sheet').length, 0);
    f.dom.window.close(); checks++;
  }

  // 14 Dec 2026, "Sell when ready": a card whose printing has no shop picture yet. The collection sheet says
  // and does what the scan tile does: the card goes on sale in Drop Rate and is listed once the picture exists.
  const SCAN_NO_PICTURE = 'No shop picture for this version yet. Sell it now and it lists by itself when the picture is ready.';
  const WAITING_LINE = 'Not on sale yet: waiting for a shop picture. It lists by itself when the picture is ready.';
  const waitingAnswer = () => ({data: {state: 'QUEUED', retrying: false, waiting_for: 'PICTURE',
    reasons: ['Waiting for a shop picture. It lists by itself when the picture is ready.'],
    item: {store_price_minor: 120, version: 4, status: 'APPROVED', sale_intent: 'FOR_SALE'}}});
  const plain = {id: 'p', name: 'Zoro', version: 3, status: 'DRAFT', sale_intent: 'PERSONAL_COLLECTION',
    market_value_minor: 120, condition: 'Near Mint', language: 'English', grouped_quantity: 1};
  const sheetButtons = f => [...sheetOf(f).querySelectorAll('.owner-sell-sheet-actions button')].map(b => b.textContent);
  const note = f => sheetOf(f).querySelector('[data-sell-no-picture]');
  const sells = f => f.calls.filter(call => call.method === 'POST');

  {
    // The sentence is the scan tile's own, word for word.
    const scan = fs.readFileSync(path.join(base, 'scan-sell.js'), 'utf8');
    const sheetSource = fs.readFileSync(path.join(base, 'owner-quick-sell.js'), 'utf8');
    assert.ok(scan.includes(`const NO_PICTURE = "${SCAN_NO_PICTURE}";`), 'scan tile sentence unchanged');
    assert.ok(sheetSource.includes(`const NO_PICTURE = "${SCAN_NO_PICTURE}";`), 'the sheet says the same sentence');
    assert.ok(scan.includes('"Sell when ready"') && sheetSource.includes('"Sell when ready"'));
    for (const source of [scan, sheetSource]) assert.doesNotMatch(source, /goes on sale now/, 'never said while the status is Not on sale yet');
    checks++;
  }

  {
    // Happy path: the sheet learns there is no picture, offers "Sell when ready", and one tap puts the card on sale.
    const f = fixture('CONSIGNOR');
    let changed = 0;
    f.w.document.addEventListener('owner-inventory-changed', () => changed++);
    f.fixed['/api/v1/owner/inventory/p/sell-picture'] = {data: {picture: 'NONE'}};
    const wrap = f.quick.rowButton(plain);
    f.w.document.getElementById('host').append(wrap);
    wrap.querySelector('button').click();
    await tick();
    assert.ok(f.calls.some(call => call.method === 'GET' && call.path === '/api/v1/owner/inventory/p/sell-picture'));
    assert.equal(sells(f).length, 0, 'opening the sheet saves nothing');
    assert.deepEqual(sheetButtons(f), ['Sell when ready']);
    assert.equal(note(f).hidden, false);
    assert.equal(note(f).textContent, SCAN_NO_PICTURE);
    assert.match(sheetOf(f).querySelector('.owner-sell-sheet-status').textContent, /^In collection\.$/);
    f.responses.push(waitingAnswer());
    await press(f, 'Sell when ready');
    assert.deepEqual(sells(f), [{path: '/api/v1/owner/inventory/p/sell', method: 'POST',
      body: {version: 3, store_price_minor: 120, condition: 'Near Mint', who_posts: 'SELF'}}], 'the ordinary sale, nothing extra');
    assert.equal(line(f).textContent, WAITING_LINE);
    assert.doesNotMatch(line(f).textContent, /cannot be listed|Try List it again|tell Drop Rate|photo/i);
    assert.equal(sheetOf(f).querySelector('.owner-sell-sheet-status').textContent, 'Not on sale yet: waiting for a shop picture.');
    assert.equal(wrap.querySelector('.owner-quick-sell-result').textContent, WAITING_LINE);
    assert.equal(note(f).hidden, true);
    assert.deepEqual(sheetButtons(f), ['Change price', 'Stop selling'], 'the seller can still stop it');
    assert.equal(changed, 1);
    f.dom.window.close(); checks++;
  }

  {
    // A picture exists, the check has no answer, the check fails, or it is another owner's card: the ordinary List it.
    for (const answer of [{data: {picture: 'READY'}}, {data: {picture: 'UNKNOWN'}}, {data: {}},
      {error: httpError(500, 'x')}, {error: httpError(404, 'Inventory item not found', 'Inventory item not found')}]) {
      const f = fixture('CONSIGNOR');
      f.fixed['/api/v1/owner/inventory/p/sell-picture'] = answer;
      f.quick.openSheet(plain); await tick();
      assert.deepEqual(sheetButtons(f), ['List it']);
      assert.equal(note(f).hidden, true);
      f.dom.window.close();
    }
    // A card already on sale is not asked about.
    const f = fixture('CONSIGNOR');
    f.quick.openSheet({...plain, status: 'APPROVED', sale_intent: 'FOR_SALE', store_price_minor: 120}); await tick();
    assert.ok(!f.calls.some(call => call.path.endsWith('/sell-picture')));
    assert.deepEqual(sheetButtons(f), ['Change price', 'Stop selling']);
    f.dom.window.close(); checks++;
  }

  {
    // The picture went missing between the check and the press (or the check never answered): same answer, same words.
    const f = fixture('CONSIGNOR');
    f.quick.openSheet(plain); await tick();
    f.responses.push(waitingAnswer());
    await press(f, 'List it');
    assert.equal(line(f).textContent, WAITING_LINE);
    assert.equal(sheetOf(f).querySelector('.owner-sell-sheet-status').textContent, 'Not on sale yet: waiting for a shop picture.');
    // A refusal that is not about the picture keeps its own words.
    const g = fixture('CONSIGNOR');
    g.quick.openSheet(plain); await tick();
    g.responses.push({data: {state: 'QUEUED', retrying: false, reasons: ['Needs its own front and back photos (graded cards, or cards that are not Near Mint).'],
      item: {store_price_minor: 120, version: 4}}});
    await press(g, 'List it');
    assert.match(line(g).textContent, /^Not on sale yet: Needs its own front and back photos .* Try List it again in a few minutes/);
    f.dom.window.close(); g.dom.window.close(); checks++;
  }

  {
    // Pressed twice: one sale. Wrong owner at the press: the plain refusal, still in the collection.
    const f = fixture('CONSIGNOR');
    f.fixed['/api/v1/owner/inventory/p/sell-picture'] = {data: {picture: 'NONE'}};
    f.quick.openSheet(plain); await tick();
    let release;
    f.responses.push({wait: new Promise(resolve => { release = resolve; })});
    const button = [...sheetOf(f).querySelectorAll('.owner-sell-sheet-actions button')][0];
    button.click(); await tick(2);
    assert.equal(button.disabled, true);
    button.click(); button.click(); await tick(2);
    assert.equal(sells(f).length, 1);
    release(waitingAnswer().data); await tick(6);
    assert.equal(line(f).textContent, WAITING_LINE);
    assert.equal(sells(f).length, 1);
    const g = fixture('CONSIGNOR');
    g.fixed['/api/v1/owner/inventory/p/sell-picture'] = {data: {picture: 'NONE'}};
    g.quick.openSheet(plain); await tick();
    g.responses.push({error: httpError(404, 'Inventory item not found', 'Inventory item not found')});
    await press(g, 'Sell when ready');
    assert.equal(line(g).textContent, 'Not on sale yet: Inventory item not found');
    assert.match(sheetOf(g).querySelector('.owner-sell-sheet-status').textContent, /^In collection\.$/);
    assert.deepEqual(sheetButtons(g), ['Sell when ready']);
    f.dom.window.close(); g.dom.window.close(); checks++;
  }

  {
    // The 25% price check stays in front of "Sell when ready".
    const f = fixture('CONSIGNOR');
    f.fixed['/api/v1/owner/inventory/p/sell-picture'] = {data: {picture: 'NONE'}};
    f.quick.openSheet(plain); await tick();
    sheetOf(f).querySelector('[data-sell-price]').value = '6.00';
    await press(f, 'Sell when ready');
    assert.equal(sells(f).length, 0);
    assert.match(sheetOf(f).querySelector('.owner-sell-sheet-confirm').textContent, /£6\.00 is far from today's value of about £1\.20/);
    f.responses.push(waitingAnswer());
    await press(f, 'Sell when ready');
    assert.equal(sells(f)[0].body.store_price_minor, 600);
    // The answer as one line, and in the older boxed form the founder queue uses.
    assert.equal(f.quick.oneLine(waitingAnswer().data).text, WAITING_LINE);
    assert.equal(f.quick.oneLine({state: 'QUEUED', waiting_for: 'PICTURE'}).tone, 'info');
    const host = f.w.document.getElementById('host');
    f.quick.render(host, waitingAnswer().data);
    assert.equal(host.querySelector('strong').textContent, 'Not on sale yet: waiting for a shop picture');
    const css = fs.readFileSync(path.join(base, 'owner-quick-sell.css'), 'utf8');
    assert.match(css, /\.owner-sell-sheet-note\[hidden\]\{display:none\}/);
    f.dom.window.close(); checks++;
  }

  // 14 Dec 2026: Sell on a row that groups several copies of one card.
  const copyRow = (id, code, created, extra = {}) => ({id, inventory_code: code, version: 2, status: 'DRAFT',
    sale_intent: 'PERSONAL_COLLECTION', created_at: created, name: 'Uta', product_type: 'CARD', condition: 'Near Mint',
    market_value_minor: 120, ...extra});
  const groupItem = (...members) => ({...members[0], grouped_quantity: members.length, group_members: members});
  const liveAnswer = (version = 3) => ({data: {state: 'LIVE', reasons: [], item: {store_price_minor: 120, version, status: 'APPROVED', sale_intent: 'FOR_SALE'}}});
  const count = f => sheetOf(f).querySelector('[data-sell-count]').textContent;
  const step = (f, name) => sheetOf(f).querySelector(`.owner-sell-sheet-count button[aria-label="${name}"]`);
  const copyLines = f => [...sheetOf(f).querySelectorAll('.owner-sell-sheet-copies li')].map(li => li.textContent);

  {
    // Happy path. The page holds two copies; the server knows four (one already on sale), oldest first.
    const f = fixture('CONSIGNOR');
    let changed = 0;
    f.w.document.addEventListener('owner-inventory-changed', () => changed++);
    const newer = copyRow('c3', 'INV-3', '2026-12-03T10:00:00Z'), older = copyRow('c2', 'INV-2', '2026-12-02T10:00:00Z');
    const wrap = f.quick.rowButton(groupItem(newer, older));
    f.w.document.getElementById('host').append(wrap);
    f.responses.push({data: {item: {version: 2}, copies: [
      {id: 'c1', inventory_code: 'INV-1', status: 'APPROVED', sale_intent: 'FOR_SALE', version: 5},
      {id: 'c2', inventory_code: 'INV-2', status: 'DRAFT', sale_intent: 'PERSONAL_COLLECTION', version: 2},
      {id: 'c3', inventory_code: 'INV-3', status: 'DRAFT', sale_intent: 'PERSONAL_COLLECTION', version: 2},
      {id: 'c4', inventory_code: 'INV-4', status: 'DRAFT', sale_intent: 'PERSONAL_COLLECTION', version: 7}]}});
    wrap.querySelector('button').click();
    await tick();
    assert.deepEqual(f.calls.map(call => [call.method, call.path]), [['GET', '/api/v1/owner/inventory/c3'],
      ['GET', '/api/v1/owner/channels?limit=1&offset=0'], ['GET', '/api/v1/owner/inventory/c2/sell-picture']],
      'opening reads the copies and the picture check (for the oldest copy not on sale) and saves nothing');
    assert.equal(sheetOf(f).querySelector('.owner-sell-sheet-status').textContent, 'You have 4 copies. On sale: 1. In collection: 3.');
    assert.match(sheetOf(f).querySelector('.owner-sell-sheet-price').textContent, /^Price each/);
    assert.equal(sheetOf(f).querySelector('[data-sell-price]').value, '1.20');
    assert.equal(sheetOf(f).querySelector('.owner-sell-sheet-count').getAttribute('aria-label'), 'How many?');
    assert.match(sheetOf(f).querySelector('.owner-sell-sheet-count').textContent, /How many\?.*of 3 not on sale/);
    assert.equal(count(f), '1', 'default is one copy');
    assert.equal(step(f, 'One fewer').disabled, true);
    step(f, 'One more').click(); step(f, 'One more').click();
    assert.equal(count(f), '3');
    assert.equal(step(f, 'One more').disabled, true, 'never more than the copies not on sale');
    step(f, 'One fewer').click();
    assert.equal(count(f), '2');
    f.responses.push(liveAnswer(3), liveAnswer(3));
    await press(f, 'List it');
    assert.deepEqual(posts(f).map(call => [call.path, call.body]), [
      ['/api/v1/owner/inventory/c2/sell', {version: 2, store_price_minor: 120, condition: 'Near Mint', who_posts: 'SELF'}],
      ['/api/v1/owner/inventory/c3/sell', {version: 2, store_price_minor: 120, condition: 'Near Mint', who_posts: 'SELF'}],
    ], 'oldest-added first, each copy its own sale with its own version');
    assert.equal(line(f).textContent, '2 copies on sale at £1.20 each.');
    assert.deepEqual(copyLines(f), ['INV-2: On sale at £1.20.', 'INV-3: On sale at £1.20.']);
    assert.equal(wrap.querySelector('.owner-quick-sell-result').textContent, '2 copies on sale at £1.20 each.');
    assert.equal(changed, 1, 'the collection is told once');
    assert.equal(sheetOf(f).querySelector('.owner-sell-sheet-status').textContent, 'You have 4 copies. On sale: 3. In collection: 1.');
    assert.equal(count(f), '1');
    assert.match(sheetOf(f).querySelector('.owner-sell-sheet-count').textContent, /of 1 not on sale/);
    // The last copy, then nothing left to sell.
    f.responses.push(liveAnswer(8));
    await press(f, 'List it');
    assert.deepEqual([posts(f).length, posts(f)[2].path, posts(f)[2].body.version], [3, '/api/v1/owner/inventory/c4/sell', 7]);
    assert.equal(line(f).textContent, 'On sale at £1.20.');
    assert.deepEqual([...sheetOf(f).querySelectorAll('.owner-sell-sheet-actions button')].map(b => b.textContent), ['Done']);
    assert.equal(sheetOf(f).querySelector('.owner-sell-sheet-count').hidden, true);
    await press(f, 'Done');
    assert.equal(f.w.document.querySelectorAll('.owner-sell-sheet').length, 0);
    f.dom.window.close(); checks++;
  }

  {
    // No answer from the copies read: the copies on the page are used, oldest-added first; default one copy.
    const f = fixture('CONSIGNOR');
    f.responses.push({error: httpError(500, 'x')});
    f.quick.openSheet(groupItem(copyRow('c9', 'INV-9', '2026-12-09T10:00:00Z'), copyRow('c7', 'INV-7', '2026-12-07T10:00:00Z'),
      copyRow('c8', 'INV-8', '2026-12-08T10:00:00Z')));
    await tick();
    f.responses.push(liveAnswer());
    assert.equal(sheetOf(f).querySelector('.owner-sell-sheet-status').textContent, 'You have 3 copies. On sale: 0. In collection: 3.');
    await press(f, 'List it');
    assert.deepEqual(posts(f).map(call => call.path), ['/api/v1/owner/inventory/c7/sell'], 'one copy, the oldest');
    assert.equal(line(f).textContent, 'On sale at £1.20.');
    f.dom.window.close(); checks++;
  }

  {
    // A refusal on one copy is reported for that copy; the others still go on sale. Another owner's copy: not found.
    const f = fixture('CONSIGNOR');
    f.responses.push({data: {}});
    f.quick.openSheet(groupItem(copyRow('c1', 'INV-1', '2026-12-01T10:00:00Z'), copyRow('c2', 'INV-2', '2026-12-02T10:00:00Z'),
      copyRow('c3', 'INV-3', '2026-12-03T10:00:00Z'), copyRow('c4', '', '2026-12-04T10:00:00Z')));
    await tick();
    for (let i = 0; i < 3; i++) step(f, 'One more').click();
    f.responses.push(liveAnswer(),
      {error: httpError(422, {state: 'BLOCKED', reasons: ['Only Near Mint raw cards can be listed right now.']})},
      {data: {state: 'QUEUED', retrying: true, reasons: [], item: {store_price_minor: 120, version: 3, status: 'APPROVED', sale_intent: 'FOR_SALE'}}},
      {error: httpError(404, 'Inventory item not found', 'Inventory item not found')});
    await press(f, 'List it');
    assert.equal(posts(f).length, 4, 'a refused copy does not stop the ones after it');
    assert.equal(line(f).textContent, '1 of 4 copies on sale at £1.20 each. Each copy is listed below.');
    assert.deepEqual(copyLines(f), [
      'INV-1: On sale at £1.20.',
      'INV-2: Not on sale yet: Only Near Mint raw cards can be listed right now.',
      'INV-3: Not on sale yet: Shopify is listing it now at £1.20. Nothing to do; check back in a few minutes.',
      'Copy 4: Not on sale yet: Inventory item not found',
    ]);
    assert.equal(sheetOf(f).querySelector('.owner-sell-sheet-status').textContent, 'You have 4 copies. On sale: 2. In collection: 2.');
    assert.match(sheetOf(f).querySelector('.owner-sell-sheet-count').textContent, /of 2 not on sale/, 'the refused copies can be tried again');
    for (const text of [line(f).textContent, ...copyLines(f)]) assert.doesNotMatch(text, /Listing review|Approved|Not listed|Preparing/);
    f.dom.window.close(); checks++;
  }

  {
    // Pressing twice: while the copies are going on sale every control is off, so nothing is sent twice.
    const f = fixture('CONSIGNOR');
    f.responses.push({data: {}});
    f.quick.openSheet(groupItem(copyRow('c1', 'INV-1', '2026-12-01T10:00:00Z'), copyRow('c2', 'INV-2', '2026-12-02T10:00:00Z'),
      copyRow('c3', 'INV-3', '2026-12-03T10:00:00Z')));
    await tick();
    step(f, 'One more').click();
    let release;
    f.responses.push({wait: new Promise(resolve => { release = resolve; })}, liveAnswer());
    const listIt = [...sheetOf(f).querySelectorAll('.owner-sell-sheet-actions button')].find(b => b.textContent === 'List it');
    listIt.click(); await tick(2);
    assert.equal(line(f).textContent, 'Putting copy 1 of 2 on sale…');
    assert.ok([listIt, step(f, 'One more'), step(f, 'One fewer')].every(control => control.disabled));
    listIt.click(); step(f, 'One more').click(); listIt.click();
    await tick(4);
    assert.equal(posts(f).length, 1, 'only the first copy has been sent');
    release(liveAnswer().data); await tick(8);
    assert.deepEqual(posts(f).map(call => call.path), ['/api/v1/owner/inventory/c1/sell', '/api/v1/owner/inventory/c2/sell']);
    assert.equal(line(f).textContent, '2 copies on sale at £1.20 each.');
    f.dom.window.close(); checks++;
  }

  {
    // The answer never arrived and the seller presses again: the copy is read, found on sale, and not sold a
    // second time; no other copy is put on sale in its place.
    const f = fixture('CONSIGNOR');
    f.responses.push({data: {}});
    f.quick.openSheet(groupItem(copyRow('c1', 'INV-1', '2026-12-01T10:00:00Z'), copyRow('c2', 'INV-2', '2026-12-02T10:00:00Z')));
    await tick();
    f.responses.push({error: httpError(409, 'This card changed. Refresh and try again.')},
      {data: {item: {version: 3, status: 'APPROVED', sale_intent: 'FOR_SALE', store_price_minor: 120}}});
    await press(f, 'List it');
    assert.deepEqual(f.calls.slice(3).map(call => [call.method, call.path]), [
      ['POST', '/api/v1/owner/inventory/c1/sell'], ['GET', '/api/v1/owner/inventory/c1']]);
    assert.equal(line(f).textContent, 'On sale at £1.20. It was already on sale, so nothing was changed.');
    assert.equal(sheetOf(f).querySelector('.owner-sell-sheet-status').textContent, 'You have 2 copies. On sale: 1. In collection: 1.');
    // A copy that only changed (not on sale) is sent once more with its new version.
    f.responses.push({error: httpError(409, 'This card changed. Refresh and try again.')},
      {data: {item: {version: 6, status: 'DRAFT', sale_intent: 'PERSONAL_COLLECTION'}}}, liveAnswer(7));
    await press(f, 'List it');
    assert.deepEqual(posts(f).slice(1).map(call => [call.path, call.body.version]),
      [['/api/v1/owner/inventory/c2/sell', 2], ['/api/v1/owner/inventory/c2/sell', 6]]);
    assert.equal(line(f).textContent, 'On sale at £1.20.');
    f.dom.window.close(); checks++;
  }

  {
    // The 25% price check is asked once, before any copy is sent. Sellers send no storage location.
    const f = fixture('CONSIGNOR');
    f.responses.push({data: {}});
    f.quick.openSheet(groupItem(copyRow('c1', 'INV-1', '2026-12-01T10:00:00Z'), copyRow('c2', 'INV-2', '2026-12-02T10:00:00Z')));
    await tick();
    step(f, 'One more').click();
    sheetOf(f).querySelector('[data-sell-price]').value = '5.00';
    await press(f, 'List it');
    assert.equal(posts(f).length, 0);
    assert.match(sheetOf(f).querySelector('.owner-sell-sheet-confirm').textContent, /£5\.00 is far from today's value of about £1\.20/);
    assert.equal(count(f), '2', 'the number chosen is kept');
    f.responses.push(liveAnswer(), liveAnswer());
    await press(f, 'List it');
    assert.deepEqual(posts(f).map(call => call.body.store_price_minor), [500, 500]);
    assert.ok(posts(f).every(call => !('storage_location_id' in call.body)));
    f.dom.window.close(); checks++;
  }

  {
    // Lead review: copies with no language recorded. The server asks on the first copy; the sheet shows the same
    // chips as for a single card, sends nothing more until one is tapped, then sends the language with every copy.
    const f = fixture('CONSIGNOR');
    const ask = () => ({error: httpError(422, {state: 'BLOCKED', reasons: ['Which language?'], needs: 'language',
      languages: ['English', 'Japanese', 'Korean']})});
    const langChips = () => [...sheetOf(f).querySelectorAll('[data-sell-languages] button')];
    f.responses.push({data: {}});
    f.quick.openSheet(groupItem(copyRow('c1', 'INV-1', '2026-12-01T10:00:00Z', {language: null}),
      copyRow('c2', 'INV-2', '2026-12-02T10:00:00Z', {language: null}), copyRow('c3', 'INV-3', '2026-12-03T10:00:00Z', {language: null})));
    await tick();
    step(f, 'One more').click();
    f.responses.push(ask());
    await press(f, 'List it');
    assert.equal(posts(f).length, 1, 'the second copy is not sent while the question is open');
    assert.deepEqual(langChips().map(chip => chip.textContent), ['English', 'Japanese', 'Korean']);
    assert.equal(line(f).textContent, 'Which language are these cards? Tap one and they go on sale at £1.20 each.');
    assert.doesNotMatch(line(f).textContent, /Not on sale yet/);
    assert.deepEqual(copyLines(f), [], 'no copy is reported as refused');
    assert.equal(count(f), '2', 'the number chosen is kept');
    assert.equal(sheetOf(f).querySelector('.owner-sell-sheet-status').textContent, 'You have 3 copies. On sale: 0. In collection: 3.');
    // Korean: said plainly, no copy listed, no further copy sent.
    f.responses.push({error: httpError(409, 'Korean cards can be kept in your collection but not sold on Drop Rate yet')}, {data: {item: {version: 2}}});
    langChips().find(chip => chip.textContent === 'Korean').click(); await tick(8);
    assert.deepEqual(posts(f).slice(1).map(call => [call.path, call.body.language]), [['/api/v1/owner/inventory/c1/sell', 'Korean']]);
    assert.equal(line(f).textContent, 'In collection. Korean cards can be kept but not sold.');
    assert.equal(langChips().find(chip => chip.textContent === 'Korean').getAttribute('aria-pressed'), 'true');
    // One tap on a language: both chosen copies go on sale with it, oldest first.
    f.responses.push(liveAnswer(), liveAnswer());
    langChips().find(chip => chip.textContent === 'Japanese').click(); await tick(8);
    assert.deepEqual(posts(f).slice(2).map(call => [call.path, call.body.language, call.body.version]),
      [['/api/v1/owner/inventory/c1/sell', 'Japanese', 2], ['/api/v1/owner/inventory/c2/sell', 'Japanese', 2]]);
    assert.equal(line(f).textContent, '2 copies on sale at £1.20 each.');
    assert.equal(sheetOf(f).querySelector('[data-sell-languages]').hidden, true);
    // The last copy on the same sheet is not asked again.
    f.responses.push(liveAnswer());
    await press(f, 'List it');
    assert.deepEqual([posts(f).at(-1).path, posts(f).at(-1).body.language], ['/api/v1/owner/inventory/c3/sell', 'Japanese']);
    // While copies are being sent, the chips are off too (the merged busy covers both rows).
    const g = fixture('CONSIGNOR');
    g.responses.push({data: {}});
    g.quick.openSheet(groupItem(copyRow('c1', 'INV-1', '2026-12-01T10:00:00Z'), copyRow('c2', 'INV-2', '2026-12-02T10:00:00Z')));
    await tick();
    g.responses.push(ask());
    await press(g, 'List it');
    let release;
    g.responses.push({wait: new Promise(resolve => { release = resolve; })});
    const chipsG = () => [...sheetOf(g).querySelectorAll('[data-sell-languages] button')];
    chipsG()[0].click(); await tick(2);
    assert.ok(chipsG().every(chip => chip.disabled) && step(g, 'One more').disabled);
    chipsG()[1].click(); chipsG()[0].click(); await tick(2);
    assert.equal(posts(g).length, 2, 'one question, one sale');
    release(liveAnswer().data); await tick(6);
    assert.equal(line(g).textContent, 'On sale at £1.20.');
    f.dom.window.close(); g.dom.window.close(); checks++;
  }

  {
    // "Sell when ready" on a grouped row: the picture check is asked about a copy that is not on sale, the button and
    // the note are the same as for a single card, and each copy answers on its own line.
    const f = fixture('CONSIGNOR');
    f.fixed['/api/v1/owner/inventory/c2/sell-picture'] = {data: {picture: 'NONE'}};
    f.responses.push({data: {}});
    f.quick.openSheet(groupItem(copyRow('c1', 'INV-1', '2026-12-01T10:00:00Z', {status: 'APPROVED', sale_intent: 'FOR_SALE'}),
      copyRow('c2', 'INV-2', '2026-12-02T10:00:00Z'), copyRow('c3', 'INV-3', '2026-12-03T10:00:00Z')));
    await tick();
    assert.deepEqual(sheetButtons(f), ['Sell when ready']);
    assert.equal(note(f).hidden, false);
    assert.equal(note(f).textContent, SCAN_NO_PICTURE);
    step(f, 'One more').click();
    assert.deepEqual(sheetButtons(f), ['Sell when ready'], 'the stepper does not change the button');
    f.responses.push(waitingAnswer(), waitingAnswer());
    await press(f, 'Sell when ready');
    assert.deepEqual(sells(f).map(call => call.path), ['/api/v1/owner/inventory/c2/sell', '/api/v1/owner/inventory/c3/sell']);
    assert.equal(line(f).textContent, 'Not on sale yet: waiting for a shop picture. The 2 copies list by themselves when the picture is ready.');
    assert.deepEqual(copyLines(f), [`INV-2: ${WAITING_LINE}`, `INV-3: ${WAITING_LINE}`]);
    assert.deepEqual(sheetButtons(f), ['Done']);
    assert.equal(note(f).hidden, true);
    // One copy waits for the picture and one is refused for another reason: each says its own.
    const g = fixture('CONSIGNOR');
    g.fixed['/api/v1/owner/inventory/c1/sell-picture'] = {data: {picture: 'NONE'}};
    g.responses.push({data: {}});
    g.quick.openSheet(groupItem(copyRow('c1', 'INV-1', '2026-12-01T10:00:00Z'), copyRow('c2', 'INV-2', '2026-12-02T10:00:00Z')));
    await tick();
    step(g, 'One more').click();
    g.responses.push(waitingAnswer(), {data: {state: 'QUEUED', retrying: false, item: {store_price_minor: 120, version: 3},
      reasons: ['The shop could not list it yet. Still needed: registered storage location.', 'There is also no shop picture for this version yet.']}});
    await press(g, 'Sell when ready');
    assert.equal(line(g).textContent, '0 of 2 copies on sale at £1.20 each. Each copy is listed below.');
    assert.equal(copyLines(g)[0], `INV-1: ${WAITING_LINE}`);
    assert.match(copyLines(g)[1], /^INV-2: Not on sale yet: The shop could not list it yet\. Still needed: registered storage location\. There is also no shop picture/);
    assert.doesNotMatch(copyLines(g)[1], /lists by itself/);
    // A grouped row whose printing has a picture keeps the ordinary List it.
    const h = fixture('CONSIGNOR');
    h.fixed['/api/v1/owner/inventory/c1/sell-picture'] = {data: {picture: 'READY'}};
    h.responses.push({data: {}});
    h.quick.openSheet(groupItem(copyRow('c1', 'INV-1', '2026-12-01T10:00:00Z'), copyRow('c2', 'INV-2', '2026-12-02T10:00:00Z')));
    await tick();
    assert.deepEqual(sheetButtons(h), ['List it']);
    assert.equal(note(h).hidden, true);
    f.dom.window.close(); g.dom.window.close(); h.dom.window.close(); checks++;
  }

  {
    // Phone first: the stepper buttons are 48 px and the row wraps.
    const css = fs.readFileSync(path.join(base, 'owner-quick-sell.css'), 'utf8');
    assert.match(css, /\.owner-sell-sheet-count\{[^}]*flex-wrap:wrap/);
    assert.match(css, /\.owner-sell-sheet-step\{min-width:48px;min-height:48px/);
    checks++;
  }

  // Every answer is one plain line.
  {
    const f = fixture('CONSIGNOR');
    const one = (answer, price) => f.quick.oneLine(answer, price).text;
    assert.equal(one({state: 'LIVE', item: {store_price_minor: 999}}), 'On sale at £9.99.');
    assert.equal(one({state: 'CHECKING', reasons: ['Cards worth £50 or more are checked by Drop Rate before they go on sale.']}, 6000),
      'Not on sale yet: Drop Rate checks this card first (Cards worth £50 or more are checked by Drop Rate before they go on sale). Nothing to do; it goes on sale at £60.00 after the check.');
    assert.equal(one({state: 'SEND_TO_DROP_RATE'}), 'Not on sale yet: send the card to Drop Rate. It goes on sale when it arrives.');
    assert.equal(one({state: 'BLOCKED', reasons: ['Only Near Mint raw cards can be listed right now.']}),
      'Not on sale yet: Only Near Mint raw cards can be listed right now.');
    assert.equal(one({state: 'QUEUED', retrying: true}, 500), 'Not on sale yet: Shopify is listing it now at £5.00. Nothing to do; check back in a few minutes.');
    for (const answer of [{state: 'LIVE'}, {state: 'BLOCKED', reasons: ['x']}, {state: 'IN_COLLECTION'}]) {
      assert.doesNotMatch(one(answer, 100), /\n/);
    }
    f.dom.window.close(); checks++;
  }

  console.log(`Owner quick sell: ${checks} sell sheet, retry, one-line answer, price check, channel and founder check-queue groups passed.`);
})().catch(error => { console.error(error); process.exitCode = 1; });
