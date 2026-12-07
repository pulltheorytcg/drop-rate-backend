/* One tap to set the finish of a card added as "Unknown" (7 Dec 2026, #1464): only for "Unknown", only
   the game's finishes, POST /api/v1/inventory/{id}/finish, a refusal said plainly. The real scanner and
   helper run in jsdom; only the network is a fake. */
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const base = path.join(__dirname, '../../backend/app/static');
const read = name => fs.readFileSync(path.join(base, name), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));
async function settle() { for (let i = 0; i < 12; i++) await tick(); }
let checks = 0;

(async () => {
  const dom = new JSDOM('<button id="launch">Scan</button>', {url: 'https://example.test', runScripts: 'outside-only', pretendToBeVisual: true});
  const w = dom.window;
  w.HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  w.HTMLDialogElement.prototype.close = function () { this.open = false; };
  w.HTMLMediaElement.prototype.play = async () => {};
  w.URL.createObjectURL = () => 'blob:preview'; w.URL.revokeObjectURL = () => {};
  w.fetch = async () => ({ok: false});
  w.eval(read('display-names.js')); w.eval(read('finish-pick.js')); w.eval(read('reference-value-display.js')); w.eval(read('scanner-flow.js'));
  const pick = w.DropRateFinishPick;

  assert.deepEqual([...pick.finishes('Pokemon')], ['Normal', 'Holofoil', 'Reverse Holofoil']);
  assert.deepEqual([...pick.finishes('One Piece')], ['Normal', 'Foil']);
  assert.deepEqual([...pick.finishes('Dragon Ball Super Masters')], ['Normal', 'Foil']);
  assert.deepEqual([...pick.finishes('Magic: The Gathering')], []); checks += 1;
  assert.equal(pick.needed({variant: 'Unknown', game: 'Pokemon'}), true);
  assert.equal(pick.needed({variant: 'Holofoil', game: 'Pokemon'}), false);
  assert.equal(pick.needed({variant: 'Unknown', game: 'Funko'}), false); checks += 1;

  // A refusal is said plainly and the buttons come back; a success says what was saved.
  const calls = [];
  let refuse = true;
  const box = pick.render({id: 'inv-1', variant: 'Unknown', game: 'One Piece'}, {request: async (url, options) => {
    calls.push([url, options.method, options.body]);
    if (refuse) throw new Error("This card is for sale: stop selling it before changing its finish");
    return {finish: 'Foil'};
  }});
  w.document.body.append(box);
  assert.deepEqual([...box.querySelectorAll('button')].map(b => b.textContent), ['Normal', 'Foil']);
  box.querySelector('[data-finish="Foil"]').click(); await settle();
  assert.deepEqual(calls[0], ['/api/v1/inventory/inv-1/finish', 'POST', '{"finish":"Foil"}']);
  assert.match(box.textContent, /stop selling it before changing its finish/);
  assert.equal(box.querySelector('[data-finish="Foil"]').disabled, false); checks += 1;
  refuse = false;
  box.querySelector('[data-finish="Foil"]').click(); await settle();
  assert.match(box.textContent, /Finish saved: Foil\./); assert.equal(box.querySelectorAll('button').length, 0); checks += 1;

  // The scanner: a card saved in "Unknown" shows the question on its row; a tap sets the finish.
  const scan = {run: {id: 'run-1', decision: 'NEEDS_REVIEW', top_catalogue_id: 'c-1', risk_flags: [],
    ai_observation: {object_type: 'CARD', game: 'Pokemon', language: 'English', card_number: '211/197', name_english_guess: 'Tyranitar ex'}},
    candidates: [{id: 'c1', catalogue_id: 'c-1', rank: 1, score: 0.95, source_kind: 'CATALOGUE',
      candidate_snapshot: {name: 'Tyranitar ex', game: 'Pokemon', card_number: '211/197', variant: 'Unknown', language: 'English', product_type: 'CARD'}}]};
  const requests = [];
  const scanner = new w.DropRateScanner.Scanner({role: 'seller', session: () => ({access_token: 't', user: {id: 'a'}}),
    request: async (url, options) => {
      requests.push([url, options?.method]);
      if (url.endsWith('/resolve')) return scan;
      if (url.endsWith('/owner/recognition-intake')) return {inventory: {id: 'inv-9', inventory_code: 'INV-9', status: 'DRAFT'},
        catalogue: {game: 'Pokemon', variant: 'Unknown', name: 'Tyranitar ex'}};
      if (url.endsWith('/finish')) return {finish: 'Holofoil'};
      return {};
    }, afterSave: async () => {}, viewInventory: () => {}});
  await scanner.recognise('data:image/jpeg;base64,AA==');
  const item = scanner.items[0];
  item.selected = item.suggested; item.status = 'matched'; item.condition = 'NEAR_MINT';
  scanner.showReview(); await settle();
  item.status = 'added'; item.finishPick = {inventory_id: 'inv-9', variant: 'Unknown', game: 'Pokemon'};
  scanner.renderReview(); await settle();
  const question = scanner.dialog.querySelector('.dr-scan-finish-pick');
  assert.ok(question, 'finish question on the added row');
  assert.deepEqual([...question.querySelectorAll('button')].map(b => b.textContent), ['Normal', 'Holofoil', 'Reverse Holofoil']);
  question.querySelector('[data-finish="Holofoil"]').click(); await settle();
  assert.ok(requests.some(([url, method]) => url === '/api/v1/inventory/inv-9/finish' && method === 'POST'));
  assert.equal(item.finishPick, null); checks += 1;
  scanner.renderReview(); await settle();
  assert.equal(scanner.dialog.querySelector('.dr-scan-finish-pick'), null, 'gone once set'); checks += 1;

  const source = read('scanner-flow.js');
  assert.match(source, /item\.finishPick = String\(savedCard\.variant \|\| ""\)\.trim\(\) === "Unknown"/);
  const sheet = read('owner-inventory.js');
  assert.match(sheet, /active\(item\) && window\.DropRateFinishPick\?\.needed\(item\)/);
  assert.match(read('owner.html'), /finish-pick\.js/);
  assert.doesNotMatch(read('finish-pick.js'), /innerHTML/); checks += 1;
  scanner.destroy(); w.close();
  console.log(`Finish one-tap (7 Dec): ${checks} finish, refusal, scanner and sheet checks passed.`);
})().catch(error => { console.error(error); process.exit(1); });
