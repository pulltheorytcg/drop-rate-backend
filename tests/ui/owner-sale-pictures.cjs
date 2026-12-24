/* Selling: a picture beside each order and each sold card (owner, 24 Dec 2026). The real
   owner-sale-pictures.js runs in jsdom; only the network is a fake.
   - Each order card and each sold card asks the owned-item picture route for its own item ID, signed in.
   - Only with the reworked Sell screen on; switch off, nothing is drawn or requested.
   - No picture (404), a provider failure (502), a non-picture answer or a thrown request leaves a blank tile.
   - A missing or malformed ID gets no tile and asks nothing; signed out, nothing is requested.
   - Redrawn rows: one tile each, the same item is not asked for twice; a row that becomes another item's
     gets that item's picture. At most four requests at once. */
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const source = fs.readFileSync(path.join(__dirname, '../../backend/app/static/owner-sale-pictures.js'), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));
const settle = async () => { for (let i = 0; i < 60; i++) await tick(); };
const id = n => `11111111-1111-4111-8111-${String(n).padStart(12, '0')}`;

function fixture({answer, session = true, sell = true}) {
  const dom = new JSDOM(`<body><main id="owner-view-sales"><div id="owner-dispatch-list"></div>
    <table><tbody id="owner-sales-body"></tbody></table><div class="hub-mobile-transactions"></div></main></body>`,
    {url: 'https://example.test', runScripts: 'outside-only'});
  const w = dom.window, doc = w.document, asked = [], revoked = [];
  let open = 0, most = 0;
  w.URL.createObjectURL = () => `blob:${asked.length}`; w.URL.revokeObjectURL = url => revoked.push(url);
  w.eval(`var state = {session: ${session ? "{access_token: 'tok'}" : 'null'}};`);
  w.fetch = async (url, options) => {
    asked.push({url, auth: options.headers.Authorization});
    open += 1; most = Math.max(most, open);
    await tick(); open -= 1;
    return answer(url);
  };
  if (sell) doc.body.dataset.druiSellReady = 'on';
  w.eval(source);
  const order = inventoryId => {
    const card = doc.createElement('article'); card.className = 'owner-dispatch-item';
    if (inventoryId !== undefined) card.dataset.inventoryId = inventoryId;
    for (const cls of ['owner-dispatch-item-head', 'owner-dispatch-product', 'owner-dispatch-meta']) {
      const part = doc.createElement('div'); part.className = cls; card.append(part);
    }
    doc.getElementById('owner-dispatch-list').append(card); return card;
  };
  const sale = inventoryId => {
    const row = doc.createElement('tr'); if (inventoryId) row.dataset.inventoryId = inventoryId;
    doc.getElementById('owner-sales-body').append(row);
    const card = doc.createElement('article'); card.className = 'hub-transaction-card';
    card.append(Object.assign(doc.createElement('div'), {className: 'hub-transaction-heading'}));
    doc.querySelector('.hub-mobile-transactions').append(card); return card;
  };
  return {w, doc, asked, revoked, order, sale, most: () => most, close: () => w.close()};
}
const png = () => ({ok: true, blob: async () => ({type: 'image/png'})});
const tiles = node => [...node.querySelectorAll(':scope > .owner-sale-thumb')];

(async () => {
  let checks = 0;
  { // An order and a sold card each ask for their own item, signed in; the tile sits before the name.
    const f = fixture({answer: png});
    const a = f.order(id(1)), s = f.sale(id(2));
    await settle();
    assert.deepEqual(f.asked.map(q => q.url).sort(), [`/api/v1/inventory/${id(1)}/image`, `/api/v1/inventory/${id(2)}/image`]);
    assert.ok(f.asked.every(q => q.auth === 'Bearer tok'));
    assert.deepEqual([...a.children].map(n => n.className),
      ['owner-dispatch-item-head', 'owner-sale-thumb', 'owner-dispatch-product', 'owner-dispatch-meta']);
    assert.equal(s.firstElementChild.className, 'owner-sale-thumb');
    assert.equal(tiles(a)[0].getAttribute('aria-hidden'), 'true');
    f.close(); checks++;
  }
  { // Sell switch off: nothing drawn, nothing asked. Turned on later: drawn then.
    const f = fixture({answer: png, sell: false});
    const a = f.order(id(1)); f.sale(id(2));
    await settle();
    assert.equal(f.doc.querySelector('.owner-sale-thumb'), null); assert.equal(f.asked.length, 0);
    f.doc.body.dataset.druiSellReady = 'on';
    await settle();
    assert.equal(tiles(a).length, 1); assert.equal(f.asked.length, 2);
    f.close(); checks++;
  }
  { // Failures leave a blank tile and the card as it was.
    for (const answer of [() => ({ok: false, status: 404}), () => ({ok: false, status: 502}),
      () => ({ok: true, blob: async () => ({type: 'text/html'})}), () => { throw new Error('offline'); }]) {
      const f = fixture({answer});
      const a = f.order(id(1));
      await settle();
      assert.equal(tiles(a).length, 1); assert.equal(a.querySelector('img'), null);
      assert.equal(f.revoked.length, 0);
      f.close();
    }
    checks++;
  }
  { // A missing or malformed ID: no tile, no request. Signed out: tile, no request.
    const f = fixture({answer: png});
    const cards = [f.order(undefined), f.order('INV-9F3A'), f.order('../../admin'), f.sale('')];
    await settle();
    assert.ok(cards.every(card => tiles(card).length === 0)); assert.equal(f.asked.length, 0);
    f.close();
    const out = fixture({answer: png, session: false});
    out.order(id(1));
    await settle();
    assert.equal(out.asked.length, 0);
    out.close(); checks++;
  }
  { // Redrawn: one tile, not asked twice; a row that becomes another item's gets that item's picture.
    const f = fixture({answer: png});
    const a = f.order(id(1));
    await settle();
    a.append(f.doc.createElement('p')); a.querySelector('.owner-dispatch-meta').textContent = 'changed';
    await settle();
    assert.equal(tiles(a).length, 1); assert.equal(f.asked.length, 1);
    a.dataset.inventoryId = id(7); a.append(f.doc.createElement('p'));
    await settle();
    assert.equal(tiles(a).length, 1); assert.equal(tiles(a)[0].dataset.inventoryId, id(7));
    assert.equal(f.asked[1].url, `/api/v1/inventory/${id(7)}/image`);
    f.close(); checks++;
  }
  { // The picture is shown only once it has loaded, and its temporary address is released. Four at a time.
    const f = fixture({answer: png});
    const made = [], create = f.doc.createElement.bind(f.doc);
    f.doc.createElement = tag => { const n = create(tag); if (tag === 'img') made.push(n); return n; };
    const cards = Array.from({length: 9}, (_, n) => f.order(id(n + 1)));
    await settle();
    assert.equal(f.asked.length, 9); assert.ok(f.most() <= 4, `most at once ${f.most()}`);
    assert.equal(cards[0].querySelector('img'), null, 'not shown before it loads');
    made[0].dispatchEvent(new f.w.Event('load'));
    assert.equal(f.doc.querySelectorAll('.owner-sale-thumb img').length, 1); assert.equal(f.revoked.length, 1);
    made[1].dispatchEvent(new f.w.Event('error'));
    assert.equal(f.doc.querySelectorAll('.owner-sale-thumb img').length, 1); assert.equal(f.revoked.length, 2);
    f.close(); checks++;
  }
  console.log(`owner-sale-pictures: ${checks} checks passed`);
})().catch(error => { console.error(error); process.exit(1); });
