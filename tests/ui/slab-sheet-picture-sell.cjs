/* The slab sheet (12 Dec 2026, with 24-J's #1571 and #1573). The real scanner and the real scan-sell.js run in jsdom;
   the official-picture module (static/slab-picture.js, 24-J) is a fake with the agreed interface; the network is a fake.
   - The grader's photo takes the card art's place only once it has loaded; the art stays until then. One node per
     place (sheet, tile), reused on redraw. Without the module the sheet is exactly as before.
   - Sell is offered on a slab once its Add could add it, for the slab's run; Sell adds through the graded intake and
     sells only when the copy comes back VERIFIED_GRADED. */
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const base = path.join(__dirname, '../../backend/app/static');
const source = fs.readFileSync(path.join(base, 'scanner-flow.js'), 'utf8');
const priceSource = fs.readFileSync(path.join(base, 'reference-value-display.js'), 'utf8');
const sellSource = fs.readFileSync(path.join(base, 'scan-sell.js'), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));
async function settle() { for (let i = 0; i < 20; i++) await tick(); await new Promise(r => setTimeout(r, 5)); for (let i = 0; i < 20; i++) await tick(); }
let checks = 0;

const SLAB = {recognition_run_id: 'slab-run-1', normalized_provider: 'PSA', normalized_certificate: '12345678',
  normalized_grade: '10', conflicts: [],
  observation: {grader: 'PSA', certificate_number: '12345678', grade: '10', card_name: 'Eevee', card_number: '078',
    set_name: 'SV5a', language: 'Japanese'},
  catalogue_label: {card_name: 'Eevee', card_number: '078', set_name: 'SV5a', language: 'Japanese'}, catalogue_search_seed: '078'};
const ROW = {key: 'c:card-1', catalogue_id: 'card-1', product_type: 'CARD', game: 'Pokemon', name: 'Eevee', set_name: 'SV5a',
  card_number: '078/066', variant: 'Holofoil', language: 'Japanese', system_code: 'POKEMON_TCG', source_kind: 'CATALOGUE'};
const SELL = {offer: 'SELL', graded: true, reasons: ['SLAB_VERIFIED_AT_ADD'], missing: ['price'], price_minor: null,
  condition: null, picture: 'READY', grace_seconds: 0, catalogue_id: 'card-1', options: {finish: [], language: []}};

function fixture({picture = true, sell = false, ready = async () => SELL, review = 'VERIFIED_GRADED'} = {}) {
  const dom = new JSDOM('<button id="launch">Scan</button>', {url: 'https://example.test', runScripts: 'outside-only', pretendToBeVisual: true});
  const w = dom.window;
  w.HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  w.HTMLDialogElement.prototype.close = function () { this.open = false; };
  w.HTMLMediaElement.prototype.play = async () => {};
  w.URL.createObjectURL = () => 'blob:preview'; w.URL.revokeObjectURL = () => {};
  w.fetch = async () => ({ok: false});
  w.eval(priceSource);
  const rendered = [];
  if (picture) w.DropRateSlabPicture = {render(ctx) {
    const element = w.document.createElement('figure'); element.className = 'dr-slab-picture';
    element.textContent = "PSA's photo of this slab"; rendered.push({ctx, element}); return element;
  }};
  if (sell) w.eval(sellSource);
  w.eval(source);
  const calls = [];
  const session = () => ({access_token: 'test-token', user: {id: 'account-a'}});
  const scanner = new w.DropRateScanner.Scanner({role: 'seller', session,
    request: async (url, options = {}) => {
      calls.push({url, ...options});
      if (url.endsWith('/grading-certificates/scan')) return SLAB;
      if (url.includes('/slab-suggestions?')) return {items: [ROW]};
      if (url.endsWith('/scan-sell/ready')) return ready(JSON.parse(options.body));
      if (url.endsWith('/owner/graded-certificate-intake')) return {inventory: {id: 'inv-1', inventory_code: 'INV-1', version: 3}};
      if (url.endsWith('/owner/inventory/inv-1') && options.method === 'GET')
        return {item: {catalogue_id: 'card-1', version: 3, condition_review_status: review}, copies: []};
      if (url.endsWith('/inv-1/sell')) return {state: 'LIVE', item: {version: 4}};
      return {};
    },
    afterSave: async () => {}, viewInventory: () => {}});
  const of = suffix => calls.filter(call => call.url.endsWith(suffix));
  return {w, scanner, calls, of, rendered, session, sheet: () => scanner.details,
    finish: () => { scanner.destroy(); w.close(); }};
}

async function slabSheet(options) {
  const f = fixture(options);
  f.scanner.setMode('GRADED');
  await f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
  f.scanner.openDetails(f.scanner.items[0]); await settle();
  return f;
}

(async () => {
  // The grader's photo: hidden, art shown, until ready; then it takes the art's place; reused on redraw.
  {
    const f = await slabSheet();
    assert.equal(f.rendered.length, 1, 'one node for the sheet');
    const {ctx, element} = f.rendered[0];
    assert.deepEqual([ctx.runId, ctx.provider, ctx.certificate, ctx.verified], ['slab-run-1', 'PSA', '12345678', false]);
    assert.equal(ctx.session, f.session, 'the session, so the module can fetch our route itself');
    const figure = element.parentElement;
    assert.match(figure.textContent, /Card art · not slab photo/);
    assert.equal(element.hidden, true, 'hidden until it has loaded');
    const art = [...figure.children].filter(child => child !== element);
    assert.ok(art.length && art.every(child => !child.hidden), 'the card art stays meanwhile');
    element.dataset.ready = 'true'; element.dispatchEvent(new f.w.Event('slabpicture:ready'));
    assert.equal(element.hidden, false); assert.ok(art.every(child => child.hidden), 'the photo takes the art\'s place');
    f.scanner.renderDetails();
    assert.equal(f.sheet().querySelector('.dr-slab-picture'), element, 'the same node after a redraw');
    assert.equal(element.hidden, false, 'shown at once when already loaded');
    assert.equal(f.rendered.length, 1);
    f.scanner.closeDetails(); f.scanner.showReview(); await settle();
    assert.equal(f.rendered.length, 2, 'its own node on the list tile');
    assert.ok(f.scanner.dialog.querySelector('.dr-scan-review-list .dr-slab-picture'));
    f.finish(); checks++;
  }
  // Without the module: the sheet is exactly as before.
  {
    const html = async options => { const f = await slabSheet(options); const out = f.sheet().innerHTML; f.finish(); return out; };
    const without = await html({picture: false});
    assert.doesNotMatch(without, /dr-slab-picture/);
    assert.match(without, /Card art · not slab photo/);
    checks++;
  }
  // Sell on a slab: asked for the slab's run; adds through the graded intake; sells only when VERIFIED_GRADED.
  for (const [review, sells] of [['VERIFIED_GRADED', true], ['NOT_REVIEWED', false]]) {
    const asked = [];
    const f = await slabSheet({picture: false, sell: true, review, ready: async body => { asked.push(body); return SELL; }});
    assert.deepEqual([asked[0]?.run_id, asked[0]?.catalogue_id], ['slab-run-1', 'card-1'], 'asked for the slab run');
    const open = f.sheet().querySelector('[data-scan-sell="open"]');
    assert.ok(open, 'Sell is offered on the slab sheet');
    const block = open.closest('.dr-scan-sell');
    assert.ok(block.previousElementSibling.classList.contains('dr-scan-detail-identity'), 'under the name and price');
    open.click(); await settle();
    const input = f.sheet().querySelector('.dr-scan-sell-price input'); input.value = '120'; input.dispatchEvent(new f.w.Event('input'));
    f.sheet().querySelector('[data-scan-sell="true"]').click(); await settle(); await settle();
    const intake = f.of('/owner/graded-certificate-intake');
    assert.equal(intake.length, 1, `one graded intake (${review})`);
    const body = JSON.parse(intake[0].body);
    assert.equal(body.certificate_number, '12345678'); assert.equal(body.selected_catalogue_id, 'card-1');
    assert.equal(f.of('/owner/recognition-intake').length, 0, 'never the raw-card intake');
    assert.equal(f.of('/inventory/inv-1/sell').length, sells ? 1 : 0, review);
    if (!sells) assert.match(f.sheet().textContent, /Drop Rate checks this slab before it goes on sale/);
    assert.equal(f.scanner.items[0].status, 'added');
    f.finish(); checks++;
  }
  // No Sell while the slab's Add could not add (no grade).
  {
    const f = await slabSheet({picture: false, sell: true});
    f.scanner.edit.grade = ''; f.scanner.items[0].scanSell = null; f.scanner.items[0].scanSellCache = {};
    f.scanner.renderDetails(); await settle();
    assert.equal(f.sheet().querySelector('[data-scan-sell]'), null, 'no Sell without a grade');
    f.finish(); checks++;
  }
  console.log(`Slab sheet: ${checks} picture, no-module, sell and not-ready checks passed.`);
})().catch(error => { console.error(error); process.exit(1); });
