/* Video review 4 Dec 2026, item A: after a failed scan (the AI service limit)
   the app pointed to search, but search was refused ("Retry the scan first…")
   and Add was greyed out: a dead end. A card found by search can always be
   added to a failed scan; the answer is a search correction marked
   RECOGNITION_INCOMPLETE. The real scanner runs in jsdom; only the network
   is a fake. */
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const base = path.join(__dirname, '../../backend/app/static');
const source = fs.readFileSync(path.join(base, 'scanner-flow.js'), 'utf8');
const priceSource = fs.readFileSync(path.join(base, 'reference-value-display.js'), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));
const settle = async () => { for (let i = 0; i < 12; i += 1) await tick(); };
let checks = 0;

const failedRun = {run: {id: 'run-failed', status: 'FAILED', decision: 'FAILED', top_catalogue_id: null,
  error_code: 'VISION_PROVIDER_ERROR', ai_observation: null}, candidates: []};
const row = {id: 'card-kid', catalogue_id: 'card-kid', key: 'c:card-kid', name: 'Eustass"Captain"Kid',
  product_type: 'CARD', game: 'One Piece', set_name: '500 Years in the Future', card_number: 'OP07-026',
  language: 'English', variant: 'Foil'};

function fixture(resolve = failedRun) {
  const dom = new JSDOM('<button id="launch">Scan</button>', {url: 'https://example.test', runScripts: 'outside-only', pretendToBeVisual: true});
  const w = dom.window;
  w.HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  w.HTMLDialogElement.prototype.close = function () { this.open = false; };
  w.HTMLMediaElement.prototype.play = async () => {};
  w.URL.createObjectURL = () => 'blob:preview'; w.URL.revokeObjectURL = () => {};
  w.fetch = async () => ({ok: false});
  w.eval(priceSource); w.eval(source);
  const calls = [];
  const scanner = new w.DropRateScanner.Scanner({role: 'seller',
    session: () => ({access_token: 'test-token', user: {id: 'account-a'}}),
    request: async (url, options = {}) => {
      calls.push({url, ...options});
      if (url.endsWith('/resolve')) return resolve;
      if (url.includes('/catalogue-browser/products?')) return {items: [row], has_more: false};
      if (url.endsWith('/games')) return {items: []};
      if (url.endsWith('/feedback')) return {};
      if (url.endsWith('/owner/recognition-intake')) return {inventory: {id: 'inv-1', inventory_code: 'INV-1', version: 1}};
      return {};
    }, afterSave: async () => {}, viewInventory: () => {}});
  scanner.startCamera = async () => {};
  return {scanner, calls, finish: () => { scanner.destroy(); w.close(); }};
}

(async () => {
  // A failed scan: search runs, the found card can be added, the answer is marked.
  {
    const f = fixture();
    await f.scanner.recognise('data:image/jpeg;base64,AA==');
    const item = f.scanner.items[0];
    assert.match(item.error, /search for the card/);
    f.scanner.openDetails(item); f.scanner.openSearch();
    f.scanner.details.querySelector('.dr-scan-search-input').value = 'OP07-026';
    f.scanner.refreshSearch(true); await settle();
    assert.ok(f.calls.some(c => c.url.includes('/catalogue-browser/products?')), 'search runs after a failed scan');
    assert.doesNotMatch(f.scanner.details.textContent, /Retry the scan first/);
    await f.scanner.chooseSearch(row); await item.pickChain; await settle();
    assert.equal(f.scanner.details.querySelector('[data-details-save]').disabled, false, 'Add works');
    await f.scanner.confirmDetails(); await settle();
    const feedback = f.calls.filter(c => c.url === '/api/v1/recognition/runs/run-failed/feedback').map(c => JSON.parse(c.body));
    assert.ok(feedback.length >= 1);
    assert.deepEqual(feedback.at(-1), {outcome: 'CORRECTED_BY_SEARCH', selected_catalogue_id: 'card-kid',
      notes: 'RECOGNITION_INCOMPLETE · chosen from search'});
    const intake = f.calls.find(c => c.url.endsWith('/owner/recognition-intake'));
    assert.equal(JSON.parse(intake.body).recognition_run_id, 'run-failed');
    assert.equal(item.status, 'added');
    f.finish(); checks++;
  }
  // Without a pick from search, a failed scan still cannot be added.
  {
    const f = fixture();
    await f.scanner.recognise('data:image/jpeg;base64,AA==');
    f.scanner.openDetails(f.scanner.items[0]);
    assert.equal(f.scanner.details.querySelector('[data-details-save]').disabled, true);
    assert.match(f.scanner.details.querySelector('.dr-scan-detail-message').textContent, /Retry this photo, or search for the card/);
    f.finish(); checks++;
  }
  // A scan that never reached the server has nothing to attach a correction to.
  {
    const f = fixture({run: null, candidates: []});
    await f.scanner.recognise('data:image/jpeg;base64,AA==');
    f.scanner.openDetails(f.scanner.items[0]); f.scanner.openSearch();
    f.scanner.details.querySelector('.dr-scan-search-input').value = 'OP07-026';
    f.scanner.refreshSearch(true); await settle();
    assert.ok(!f.calls.some(c => c.url.includes('/catalogue-browser/products?')));
    f.finish(); checks++;
  }
  console.log(`Failed scan, search and add (video review 4 Dec, item A): ${checks} scenarios passed.`);
})().catch(error => { console.error(error); process.exit(1); });
