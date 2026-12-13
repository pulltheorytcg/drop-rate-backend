// Plan 27 (Fable, 11 Dec 2026): "Sell for £X" on the scanner tile (static/scan-sell.js).
// Undo inside the 10 s window publishes nothing; after it the card is added and sold with origin SCAN_SELL;
// Stop selling withdraws it. The owner's ruling (11 Dec 2026): on a sellable raw card the Sell button is always
// there; a missing price, finish or language is opened by the button; several printings open in place, each with its
// price, and a tapped printing sells (never a silent pick); a card that cannot be sold gets one line saying why;
// nothing only while the switch is off for everyone; a flag that arrives during the window cancels the sale.
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const source = fs.readFileSync(path.join(__dirname, '../../backend/app/static/scan-sell.js'), 'utf8');
const tick = async (n = 6) => { for (let i = 0; i < n; i++) await new Promise(resolve => setTimeout(resolve, 2)); };

function page() {
  const dom = new JSDOM('<body><div id="tile"></div></body>', {url: 'https://example.test/owner', runScripts: 'outside-only'});
  dom.window.eval(source);
  return dom.window;
}

function harness(w, {ready, sellState = 'LIVE'} = {}) {
  const calls = [], added = [];
  const copy = {catalogue_id: null, version: 1};      // the saved copy the tile reads back after adding
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  const answers = Array.isArray(ready) ? [...ready] : null;
  const request = async (url, options = {}) => {
    const body = options.body ? JSON.parse(options.body) : null;
    calls.push({url, body});
    if (url === '/api/v1/owner/scan-sell/ready') {
      return answers ? (answers.length > 1 ? answers.shift() : answers[0]) : typeof ready === 'function' ? ready(body) : ready;
    }
    if (url === '/api/v1/owner/scan-sell/events') return {kept: 1};
    // The copy route answers {item, copies} (owner_inventory.details), never a bare copy.
    if (url === '/api/v1/owner/inventory/inv-1' && options.method === 'GET') return {item: {...copy}, copies: []};
    if (url === '/api/v1/inventory/inv-1/finish') { copy.catalogue_id = copy.finishTarget || copy.catalogue_id; copy.version += 1; return {catalogue_id: copy.catalogue_id}; }
    if (url.endsWith('/sell')) return {state: sellState, item: {version: body.version + 1}, reasons: sellState === 'LIVE' ? [] : ['Approved. Shopify listing is switched off right now.']};
    if (url.endsWith('/stop-selling')) return {state: 'IN_COLLECTION'};
    throw new Error('unexpected ' + url);
  };
  const ctx = {runId: 'run-1', catalogueId: 'cat-1', scanStartedAt: Date.now() - 21000, request,
    add: async catalogueId => { added.push(catalogueId); copy.catalogue_id = copy.forceSaved || catalogueId; return {inventory_id: 'inv-1', version: 1}; },
    wait: () => gate, states: [], onState: state => ctx.states.push(state)};
  return {ctx, calls, added, copy, release, events: () => calls.filter(c => c.url.endsWith('/events')).map(c => c.body.event)};
}

const openIt = (box, label) => {
  const button = box.querySelector('[data-scan-sell="open"]');
  assert.ok(button, 'the Sell button is there');
  if (label) assert.equal(button.textContent, label);
  assert.equal(button.disabled, false);
  button.click();
};

const SELL = {offer: 'SELL', reasons: ['SINGLE_PRINTING'], missing: [], price_minor: 420, price_label: 'eBay asking',
  condition: 'Near Mint', picture: 'READY', grace_seconds: 10, catalogue_id: 'cat-1', options: {finish: [], language: []}};

(async () => {
  // 1. Switched off for everyone: nothing on the tile (exactly as today).
  {
    const w = page();
    for (const reasons of [['SWITCHED_OFF'], ['FLAG_OFF'], []]) {
      assert.equal(w.DropRateScanSell.render({offer: 'OFF', reasons, missing: []}, {}), null, reasons.join());
    }
    assert.equal(w.DropRateScanSell.render(null, {}), null);
    const none = await w.DropRateScanSell.offer({runId: 'r', catalogueId: null, request: async () => { throw new Error('no call'); }});
    assert.equal(none.offer, 'ADD_ONLY');                          // a library card not yet in the catalogue
    const failed = await w.DropRateScanSell.offer({runId: 'r', catalogueId: 'c', request: async () => { throw new Error('500'); }});
    assert.equal(failed.offer, 'OFF');                             // the check failing never shows Sell
  }

  // 1b. Whenever Sell is not there for a reason the seller can act on, the tile says why, in one line, no button.
  {
    const w = page();
    const said = (answer) => {
      const box = w.DropRateScanSell.render({missing: [], ...answer}, {});
      assert.ok(box, JSON.stringify(answer));
      assert.equal(box.querySelector('button'), null, 'a reason line, never a Sell button');
      assert.equal(box.querySelector('[data-scan-sell]'), null);
      assert.equal(box.querySelector('[role="status"]').textContent, box.textContent);
      return box.textContent;
    };
    assert.match(said({offer: 'OFF', reasons: ['READY_CHECK_FAILED']}), /couldn't be checked just now/);
    assert.equal(said({offer: 'OFF', reasons: ['NOT_FOR_THIS_ACCOUNT']}), "Sell isn't available for this account yet. Use Add.");
    assert.match(said({offer: 'ADD_ONLY', reasons: ['GRADED_SLAB']}), /^Graded slabs can't be sold from the scan yet/);
    assert.equal(said({offer: 'ADD_ONLY', reasons: ['KOREAN']}), 'Korean cards can be kept but not sold.');
    assert.match(said({offer: 'ADD_ONLY', reasons: ['NOT_FOUND']}), /isn't in our catalogue/);
    assert.match(said({offer: 'ADD_ONLY', reasons: ['NOT_IN_CATALOGUE']}), /isn't in our catalogue/);
    assert.match(said({offer: 'ADD_ONLY', reasons: ['NOT_A_CARD']}), /^Only single cards/);
    assert.match(said({offer: 'ADD_ONLY', reasons: ['PAID_CHECK_FLAGGED']}), /not sure this match is right/);
    assert.match(said({offer: 'ADD_ONLY', reasons: ['SOMETHING_NEW']}), /can't be sold from the scan/);
    assert.equal(w.DropRateScanSell.render({offer: 'ADD_ONLY', reasons: ['KOREAN'], missing: []}, {}).dataset.scanSellWhy, 'ADD_ONLY');
    // The text is never HTML.
    assert.equal(w.DropRateScanSell.render({offer: 'ADD_ONLY', reasons: ['KOREAN'], missing: []}, {}).querySelectorAll('*').length, 1);
  }

  // 2. Sell: the price on the button, Near Mint shown, Undo inside the window publishes nothing.
  {
    const w = page(); const h = harness(w, {ready: SELL});
    const box = w.DropRateScanSell.render(SELL, h.ctx); w.document.getElementById('tile').append(box);
    const sell = box.querySelector('[data-scan-sell]');
    assert.equal(sell.textContent, 'Sell for £4.20');
    assert.match(box.textContent, /Near Mint · Change/);
    sell.click(); await tick();
    assert.match(box.textContent, /Going on sale at £4\.20 · Undo/);
    box.querySelector('[data-scan-sell-undo]').click(); await tick();
    h.release(); await tick();
    assert.deepEqual(h.added, [], 'Undo must not add the card');
    assert.equal(h.calls.filter(c => c.url.endsWith('/sell')).length, 0, 'Undo must not publish');
    assert.deepEqual(h.events(), ['OFFERED', 'TAPPED', 'UNDONE']);
    assert.equal(box.querySelector('[data-scan-sell]').textContent, 'Sell for £4.20');   // the offer is back
  }

  // 3. After the window: re-checked, added, sold with origin SCAN_SELL, then Stop selling withdraws it.
  {
    const w = page(); const h = harness(w, {ready: SELL});
    const box = w.DropRateScanSell.render(SELL, h.ctx);
    box.querySelector('[data-scan-sell]').click(); await tick();
    h.release(); await tick(10);
    const sale = h.calls.find(c => c.url === '/api/v1/owner/inventory/inv-1/sell');
    assert.deepEqual(sale.body, {version: 1, store_price_minor: 420, condition: 'Near Mint', origin: 'SCAN_SELL'});
    assert.deepEqual(h.added, ['cat-1']);
    assert.equal(h.calls.filter(c => c.url === '/api/v1/owner/scan-sell/ready').length, 1, 'checked again before publishing');
    assert.match(box.textContent, /On sale at £4\.20 · Stop selling/);
    const live = h.calls.find(c => c.url.endsWith('/events') && c.body.event === 'LIVE');
    assert.ok(live.body.seconds >= 21 && live.body.inventory_id === 'inv-1');
    box.querySelector('[data-scan-sell-stop]').click(); await tick();
    const stop = h.calls.find(c => c.url === '/api/v1/owner/inventory/inv-1/stop-selling');
    assert.deepEqual(stop.body, {version: 2});
    assert.match(box.textContent, /Stopped\. It stays in your collection\./);
    assert.deepEqual(h.events(), ['OFFERED', 'TAPPED', 'LIVE', 'STOPPED']);
    assert.deepEqual(h.ctx.states, ['GOING', 'LIVE', 'STOPPED']);
  }

  // 4. A paid-answer flag that arrives during the window cancels the sale: nothing added or published.
  {
    const w = page(); const h = harness(w, {ready: {offer: 'ADD_ONLY', reasons: ['PAID_CHECK_FLAGGED'], missing: []}});
    const box = w.DropRateScanSell.render(SELL, h.ctx);
    box.querySelector('[data-scan-sell]').click(); await tick();
    h.release(); await tick(8);
    assert.deepEqual(h.added, []);
    assert.equal(h.calls.filter(c => c.url.endsWith('/sell')).length, 0);
    assert.match(box.textContent, /Not put on sale/);
    assert.deepEqual(h.ctx.states, ['GOING', 'CANCELLED']);
  }

  // 5. Condition: one tap to change, chips from the app's list; the sale carries the choice.
  {
    const w = page(); const h = harness(w, {ready: SELL});
    const box = w.DropRateScanSell.render(SELL, h.ctx);
    box.querySelector('[data-change-condition]').click();
    const chips = [...box.querySelectorAll('[data-chips="condition"] button')].map(b => b.textContent);
    assert.deepEqual(chips, ['Near Mint', 'Lightly Played', 'Moderately Played', 'Heavily Played', 'Damaged']);
    box.querySelector('[data-chips="condition"] [data-value="Lightly Played"]').click();
    assert.match(box.textContent, /Lightly Played · Change/);
    box.querySelector('[data-scan-sell]').click(); await tick(); h.release(); await tick(10);
    assert.equal(h.calls.find(c => c.url.endsWith('/sell')).body.condition, 'Lightly Played');
  }

  // 6. Missing price: typed on the tile (at least £1) before Sell is possible.
  {
    const w = page(); const answer = {...SELL, price_minor: null, missing: ['price']};
    const h = harness(w, {ready: answer});
    const box = w.DropRateScanSell.render(answer, h.ctx);
    assert.equal(box.querySelector('.dr-scan-sell-price'), null, 'the price box waits for the tap');
    assert.match(box.textContent, /Near Mint · Change/, 'the condition is shown before the tap');
    openIt(box, 'Sell · set price');
    const sell = box.querySelector('[data-scan-sell="true"]');
    assert.equal(sell.disabled, true);
    assert.match(box.textContent, /No price yet: enter one\./, 'the missing price is said in words');
    const input = box.querySelector('.dr-scan-sell-price input');
    input.value = '0.50'; input.dispatchEvent(new w.Event('input'));
    assert.equal(sell.disabled, true);
    input.value = '3.75'; input.dispatchEvent(new w.Event('input'));
    assert.equal(sell.disabled, false); assert.equal(sell.textContent, 'Sell for £3.75');
    sell.click(); await tick(); h.release(); await tick(10);
    assert.equal(h.calls.find(c => c.url.endsWith('/sell')).body.store_price_minor, 375);
  }

  // 7. Missing finish: chips; the choice asks again and sells the chosen version's own card at its own price.
  {
    const w = page();
    const unknown = {...SELL, price_minor: null, missing: ['finish', 'price'], options: {finish: ['Normal', 'Reverse Holofoil'], language: []}};
    const chosen = {...SELL, price_minor: 150, catalogue_id: 'cat-reverse'};
    const h = harness(w, {ready: body => (body.finish === 'Reverse Holofoil' ? chosen : unknown)});
    const box = w.DropRateScanSell.render(unknown, h.ctx);
    openIt(box, 'Sell · choose finish');
    assert.equal(box.querySelector('[data-scan-sell]').disabled, true);
    assert.equal(box.querySelector('.dr-scan-sell-price'), null, 'price waits for the finish');
    box.querySelector('[data-chips="finish"] [data-value="Reverse Holofoil"]').click(); await tick(6);
    assert.equal(box.querySelector('[data-scan-sell]').textContent, 'Sell for £1.50');
    box.querySelector('[data-scan-sell]').click(); await tick(); h.release(); await tick(10);
    assert.deepEqual(h.added, ['cat-reverse']);
  }

  // 8. Missing language: chips, as for finish.
  {
    const w = page();
    const blank = {...SELL, missing: ['language'], options: {finish: [], language: ['English', 'Japanese']}};
    const h = harness(w, {ready: body => (body.language === 'Japanese' ? {...SELL, catalogue_id: 'cat-jp', price_minor: 900} : blank)});
    const box = w.DropRateScanSell.render(blank, h.ctx);
    openIt(box, 'Sell · choose language');
    box.querySelector('[data-chips="language"] [data-value="Japanese"]').click(); await tick(6);
    assert.equal(box.querySelector('[data-scan-sell]').textContent, 'Sell for £9.00');
  }

  // 9. No shop picture: offered as "Sell when ready" with the reason on the tile; a non-LIVE answer is said plainly.
  {
    const w = page(); const answer = {...SELL, picture: 'NONE'};
    const h = harness(w, {ready: answer, sellState: 'QUEUED'});
    const box = w.DropRateScanSell.render(answer, h.ctx);
    assert.equal(box.querySelector('[data-scan-sell]').textContent, 'Sell when ready for £4.20');
    assert.match(box.textContent, /No shop picture for this version yet/);
    box.querySelector('[data-scan-sell]').click(); await tick(); h.release(); await tick(10);
    assert.match(box.textContent, /Shopify listing is switched off/);
    assert.ok(box.querySelector('[data-scan-sell-stop]'), 'a queued sale can still be stopped');
    assert.deepEqual(h.ctx.states, ['GOING', 'NOT_LIVE']);
  }

  // 10. Text only, never HTML.
  {
    const w = page(); const h = harness(w, {ready: SELL, sellState: 'CHECKING'});
    h.ctx.request = (orig => async (url, options) => (url.endsWith('/sell')
      ? {state: 'CHECKING', item: {version: 2}, reasons: ['<img src=x onerror=alert(1)>']} : orig(url, options)))(h.ctx.request);
    const box = w.DropRateScanSell.render(SELL, h.ctx);
    box.querySelector('[data-scan-sell]').click(); await tick(); h.release(); await tick(10);
    assert.equal(box.querySelector('img'), null);
    assert.match(box.textContent, /<img src=x/);
  }


  // 11. The added copy must be the version shown: a chosen finish is applied with the finish route, then sold.
  {
    const w = page();
    const unknown = {...SELL, price_minor: null, missing: ['finish', 'price'], options: {finish: ['Normal', 'Reverse Holofoil'], language: []}};
    const chosen = {...SELL, price_minor: 150, catalogue_id: 'cat-reverse'};
    const h = harness(w, {ready: body => (body.finish === 'Reverse Holofoil' ? chosen : unknown)});
    h.copy.forceSaved = 'cat-1'; h.copy.finishTarget = 'cat-reverse';     // the scanner added its own suggestion
    const box = w.DropRateScanSell.render(unknown, h.ctx);
    openIt(box);
    box.querySelector('[data-chips="finish"] [data-value="Reverse Holofoil"]').click(); await tick(6);
    box.querySelector('[data-scan-sell]').click(); await tick(); h.release(); await tick(14);
    assert.deepEqual(h.calls.find(c => c.url === '/api/v1/inventory/inv-1/finish').body, {finish: 'Reverse Holofoil'});
    assert.equal(h.calls.find(c => c.url.endsWith('/sell')).body.version, 2);
    assert.match(box.textContent, /On sale at £1\.50/);
  }

  // 12. A copy that is still another version is left added and unsold, said plainly.
  {
    const w = page(); const h = harness(w, {ready: SELL});
    h.copy.forceSaved = 'cat-other';
    const box = w.DropRateScanSell.render(SELL, h.ctx);
    box.querySelector('[data-scan-sell]').click(); await tick(); h.release(); await tick(12);
    assert.equal(h.calls.filter(c => c.url.endsWith('/sell')).length, 0);
    assert.match(box.textContent, /not put on sale: it was saved as a different printing/);
    assert.deepEqual(h.ctx.states, ['GOING', 'NOT_LIVE']);
  }

  // 13. Several printings, different prices: "Sell · choose version" opens them in place, each with its price; the
  //     tapped printing is asked again (version_tapped) and goes straight into the 10 s window; Undo sells nothing.
  const VERSIONS = {offer: 'VERSIONS', reasons: ['PRINTING_NOT_CERTAIN'], missing: [], catalogue_id: 'cat-1', condition: 'Near Mint',
    versions: [{catalogue_id: 'cat-1', label: 'Royal Blood · English · Normal', price_minor: 250},
               {catalogue_id: 'cat-2', label: 'PRB-02 · English · Normal', price_minor: 800}], likely_catalogue_id: null};
  {
    const w = page();
    const h = harness(w, {ready: body => ({...SELL, catalogue_id: body.catalogue_id, price_minor: body.catalogue_id === 'cat-2' ? 800 : 250})});
    const box = w.DropRateScanSell.render(VERSIONS, h.ctx);
    const sell = box.querySelector('[data-scan-sell="versions"]');
    assert.equal(sell.textContent, 'Sell · choose version');
    assert.match(box.textContent, /Near Mint · Change/);
    assert.equal(box.querySelector('[data-scan-sell-version]'), null, 'the printings open on the tap');
    sell.click();
    const tiles = [...box.querySelectorAll('[data-scan-sell-version]')];
    assert.deepEqual(tiles.map(t => t.textContent), ['Royal Blood · English · Normal£2.50', 'PRB-02 · English · Normal£8.00']);
    assert.equal(box.querySelector('.is-likely'), null, 'none preselected when the picture does not separate them');
    assert.deepEqual(h.added, []); assert.equal(h.events().includes('TAPPED'), false, 'opening the printings sells nothing');
    tiles[1].click(); await tick();
    const asked = h.calls.filter(c => c.url.endsWith('/ready'));
    assert.deepEqual([asked[0].body.catalogue_id, asked[0].body.version_tapped], ['cat-2', true]);
    assert.match(box.textContent, /Going on sale: PRB-02 · English · Normal at £8\.00/, 'the printing is named');
    box.querySelector('[data-scan-sell-undo]').click(); await tick();
    h.release(); await tick(10);
    assert.deepEqual(h.added, []); assert.equal(h.calls.filter(c => c.url.endsWith('/sell')).length, 0);
    assert.deepEqual(h.ctx.states, ['GOING', 'UNDONE']);
    assert.ok(box.querySelector('[data-scan-sell="true"]'), 'after Undo the chosen printing is offered again');
    assert.match(box.textContent, /Version: PRB-02 · English · Normal/);
  }

  // 14. ...and without Undo the tapped printing, and only it, is added and sold at its own price.
  {
    const w = page();
    const h = harness(w, {ready: body => ({...SELL, catalogue_id: body.catalogue_id, price_minor: body.catalogue_id === 'cat-2' ? 800 : 250})});
    const box = w.DropRateScanSell.render(VERSIONS, h.ctx);
    box.querySelector('[data-scan-sell="versions"]').click();
    box.querySelector('[data-scan-sell-version="cat-2"]').click(); await tick();
    h.release(); await tick(12);
    assert.deepEqual(h.added, ['cat-2']);
    const sold = h.calls.find(c => c.url.endsWith('/sell')).body;
    assert.deepEqual([sold.store_price_minor, sold.origin, sold.condition], [800, 'SCAN_SELL', 'Near Mint']);
    const rechecks = h.calls.filter(c => c.url.endsWith('/ready')).map(c => [c.body.catalogue_id, c.body.version_tapped]);
    assert.deepEqual(rechecks, [['cat-2', true], ['cat-2', true]], 'the check before publishing is for the tapped printing');
    assert.match(box.textContent, /On sale at £8\.00 \(PRB-02 · English · Normal\)/);
  }

  // 15. One price for every printing: "Sell for £X" on the button, but the tap still opens the printings (never a
  //     silent pick). A picture that clearly separates them puts that one first as "We think it's this one".
  {
    const w = page(); const h = harness(w, {ready: SELL});
    const same = {...VERSIONS, likely_catalogue_id: 'cat-2', versions: VERSIONS.versions.map(v => ({...v, price_minor: 420}))};
    const box = w.DropRateScanSell.render(same, h.ctx);
    const sell = box.querySelector('[data-scan-sell="versions"]');
    assert.equal(sell.textContent, 'Sell for £4.20');
    sell.click(); await tick();
    assert.deepEqual(h.added, []); assert.equal(h.calls.filter(c => c.url.endsWith('/ready')).length, 0);
    const tiles = [...box.querySelectorAll('[data-scan-sell-version]')];
    assert.equal(tiles[0].dataset.scanSellVersion, 'cat-2');
    assert.match(tiles[0].textContent, /^We think it's this one/);
    assert.equal(tiles.length, 2, 'the others stay one tap away');
  }

  // 16. A printing that cannot be sold says why; nothing is added. A printing without a price opens the price box.
  {
    const w = page();
    const h = harness(w, {ready: body => (body.catalogue_id === 'cat-2' ? {offer: 'ADD_ONLY', reasons: ['KOREAN'], missing: []}
      : {...SELL, catalogue_id: 'cat-1', price_minor: null, missing: ['price']})});
    const box = w.DropRateScanSell.render(VERSIONS, h.ctx);
    box.querySelector('[data-scan-sell="versions"]').click();
    box.querySelector('[data-scan-sell-version="cat-2"]').click(); await tick();
    assert.match(box.textContent, /Korean cards can be kept but not sold/);
    box.querySelector('[data-scan-sell-version="cat-1"]').click(); await tick();
    assert.ok(box.querySelector('.dr-scan-sell-price input'), 'the price box is open');
    assert.deepEqual(h.added, []);
    const input = box.querySelector('.dr-scan-sell-price input');
    input.value = '5'; input.dispatchEvent(new w.Event('input'));
    box.querySelector('[data-scan-sell="true"]').click(); await tick(); h.release(); await tick(12);
    assert.deepEqual(h.added, ['cat-1']);
    assert.equal(h.calls.find(c => c.url.endsWith('/sell')).body.store_price_minor, 500);
  }

  // 17. The OFFERED trail says which kind of offer it was.
  {
    const w = page(); const h = harness(w, {ready: SELL});
    w.DropRateScanSell.render(VERSIONS, h.ctx); await tick();
    const offered = h.calls.find(c => c.url.endsWith('/events')).body;
    assert.deepEqual([offered.event, offered.offer, offered.price_minor], ['OFFERED', 'VERSIONS', null]);
  }

  // 18. A guide price under the £1 minimum is said, never pre-filled: on the printing tiles and in the price box.
  {
    const w = page();
    const low = {...VERSIONS, versions: [{catalogue_id: 'cat-1', label: 'Royal Blood · English · Foil', price_minor: null, guide_minor: 13},
                                         {catalogue_id: 'cat-2', label: 'PRB-02 · English · Foil', price_minor: null, guide_minor: null}]};
    const h = harness(w, {ready: body => ({...SELL, catalogue_id: body.catalogue_id, price_minor: null, missing: ['price'],
      guide_minor: body.catalogue_id === 'cat-1' ? 13 : undefined})});
    const box = w.DropRateScanSell.render(low, h.ctx);
    assert.equal(box.querySelector('[data-scan-sell="versions"]').textContent, 'Sell · choose version');
    box.querySelector('[data-scan-sell="versions"]').click();
    const prices = [...box.querySelectorAll('.dr-scan-sell-version-price')].map(p => p.textContent);
    assert.deepEqual(prices, ['Guide £0.13 (under £1)', 'No price yet']);
    box.querySelector('[data-scan-sell-version="cat-1"]').click(); await tick();
    assert.match(box.textContent, /Guide £0\.13 \(under £1 minimum\): set your price\./);
    assert.equal(box.querySelector('.dr-scan-sell-price input').value, '', 'never pre-filled');
    assert.equal(box.querySelector('[data-scan-sell="true"]').disabled, true);
  }

  // 19. Undo, then Sell again: the window line stands alone (the old "Not put on sale." is cleared).
  {
    const w = page(); const h = harness(w, {ready: SELL});
    const box = w.DropRateScanSell.render(SELL, h.ctx);
    box.querySelector('[data-scan-sell]').click(); await tick();
    box.querySelector('[data-scan-sell-undo]').click(); await tick();
    assert.match(box.textContent, /Not put on sale\./);
    box.querySelector('[data-scan-sell="true"]').click(); await tick();
    assert.equal(box.textContent, 'Going on sale at £4.20 · Undo');
  }

  // 20. A slab (12 Dec 2026): no raw condition line; its price is set by the seller; sold only if it came back
  //     VERIFIED_GRADED from its grader's record; otherwise it stays added, unsold, said plainly.
  {
    const SLAB = {offer: 'SELL', graded: true, reasons: ['SLAB_VERIFIED_AT_ADD'], missing: ['price'], price_minor: null,
      condition: null, picture: 'READY', grace_seconds: 10, catalogue_id: 'cat-1', options: {finish: [], language: []}};
    for (const [review, sells] of [['VERIFIED_GRADED', true], ['NOT_REVIEWED', false]]) {
      const w = page(); const h = harness(w, {ready: SLAB});
      h.ctx.request = (orig => async (url, options = {}) => (url === '/api/v1/owner/inventory/inv-1' && options.method === 'GET'
        ? {item: {catalogue_id: 'cat-1', version: 1, condition_review_status: review}, copies: []} : orig(url, options)))(h.ctx.request);
      const box = w.DropRateScanSell.render(SLAB, h.ctx);
      assert.doesNotMatch(box.textContent, /Near Mint/);
      assert.match(box.textContent, /Graded slab · verified by its grader's record when added/);
      openIt(box, 'Sell · set price');
      const input = box.querySelector('.dr-scan-sell-price input'); input.value = '120'; input.dispatchEvent(new w.Event('input'));
      box.querySelector('[data-scan-sell="true"]').click(); await tick(); h.release(); await tick(12);
      assert.equal(h.calls.filter(c => c.url.endsWith('/sell')).length, sells ? 1 : 0, review);
      if (!sells) assert.match(box.textContent, /Drop Rate checks this slab before it goes on sale/);
    }
  }

  console.log('scan sell tile: ok');
})().catch(error => { console.error(error); process.exit(1); });
