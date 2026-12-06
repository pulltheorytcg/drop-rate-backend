// Package 24-B: a scan's answer is saved the moment the seller chooses it,
// unsaved scans come back as "N cards waiting to be added", "none of these" is
// recorded, and a slab's choice is recorded against its own scan row.
// The real scanner script runs in jsdom; only the network is a fixture.
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const source = fs.readFileSync(path.join(__dirname, '../../backend/app/static/scanner-flow.js'), 'utf8');
const priceSource = fs.readFileSync(path.join(__dirname, '../../backend/app/static/reference-value-display.js'), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));
const settle = async () => { for (let i = 0; i < 6; i += 1) await tick(); };
let checks = 0;

function fixture(role, request, options = {}) {
  const dom = new JSDOM('<button id="launch">Scan</button>', {url:'https://example.test', runScripts:'outside-only', pretendToBeVisual:true});
  const w = dom.window;
  w.HTMLDialogElement.prototype.showModal = function(){ this.open = true; };
  w.HTMLDialogElement.prototype.close = function(){ this.open = false; };
  w.HTMLMediaElement.prototype.play = async () => {};
  w.URL.createObjectURL = () => 'blob:preview';
  w.URL.revokeObjectURL = () => {};
  w.fetch = async () => ({ok:false});
  w.eval(priceSource); w.eval(source);
  const session = {value:{access_token:'test-token',user:{id:'account-a'}}};
  const calls = [];
  let saves = 0;
  const scanner = new w.DropRateScanner.Scanner({role, session: () => session.value,
    // The phone's stage timings (#1332) are posted on the next frame: answered at once and
    // kept out of the counted calls, as in scanner-flow.cjs (#1344).
    request: async (url, o) => { if (String(url).endsWith('/client-timing')) return {};
      calls.push({url,...o}); return request(url, o); },
    afterSave: async () => { saves += 1; }, viewInventory: () => {}, ...options});
  scanner.startCamera = async () => {};
  return {dom, w, scanner, calls, afterSaves: () => saves, finish: () => { scanner.destroy(); dom.window.close(); }};
}

const card = (n, extra = {}) => ({id:'candidate-'+n,catalogue_id:'card-'+n,rank:n,score:1-n/100,source_kind:'CATALOGUE',
  market_value_minor:1500,candidate_snapshot:{name:'Card '+n,game:'One Piece',card_number:'OP11-11'+n,
    language:'English',variant:'Standard art',product_type:'CARD'},...extra});
const reviewRun = (decision = 'NEEDS_REVIEW', candidates = [card(1), card(2), card(3)]) =>
  ({run:{id:'run-1',decision,top_catalogue_id:'card-1'},candidates});
const posts = (f, suffix) => f.calls.filter(call => call.method === 'POST' && call.url.endsWith(suffix));
const intakes = f => f.calls.filter(call => call.headers?.['Idempotency-Key']);
const tile = (f, n) => [...f.scanner.details.querySelectorAll('.dr-scan-alternative')][n];
const waitingRow = (n, extra = {}) => ({run_id:'wait-run-'+n,feedback_id:'00000000-0000-4000-8000-00000000000'+n,
  outcome:'CORRECTED_TO_CANDIDATE',catalogue:{id:'wait-card-'+n,name:'Waiting card '+n,language:'English'},...extra});

(async () => {
  // Picking a suggestion saves the answer at once; "Add to collection" then only does the intake.
  for (const role of ['seller', 'founder']) {
    const f = fixture(role, async url => url.endsWith('/resolve') ? reviewRun()
      : url.endsWith('/feedback') ? {} : url.endsWith('/waiting') ? {items:[]} : {inventory:{inventory_code:'INV-1'}});
    await f.scanner.recognise('data:image/jpeg;base64,AA=='); const item = f.scanner.items[0];
    assert.equal(item.status, 'unresolved'); assert.equal(item.selected, null);
    f.scanner.openDetails(item); tile(f, 1).click(); await settle();
    // Video review 6 Dec 2026: a tap settles briefly (taps between versions are one answer).
    assert.equal(posts(f, '/feedback').length, 0); assert.equal(item.pick.state, 'pending');
    f.scanner.flushPick(item); await item.pickChain;            // what the settle timer does
    const answers = posts(f, '/feedback');
    assert.equal(answers.length, 1, 'The choice is sent once it settles');
    assert.equal(answers[0].url, '/api/v1/recognition/runs/run-1/feedback');
    assert.deepEqual(JSON.parse(answers[0].body), {outcome:'CORRECTED_TO_CANDIDATE',selected_catalogue_id:'card-2',notes:'chosen from scan suggestions (option 2)'});
    assert.equal(intakes(f).length, 0, 'Choosing never adds to the collection');
    assert.equal(item.pick.state, 'saved'); assert.equal(item.selected.catalogue_id, 'card-2'); assert.equal(item.status, 'matched');
    assert.equal(f.scanner.details.querySelector('[data-details-save]').disabled, false);
    await f.scanner.confirmDetails();
    assert.equal(posts(f, '/feedback').length, 1, 'Add does not send the saved choice again');
    assert.equal(intakes(f).length, 1); assert.equal(item.status, 'added');
    assert.equal(intakes(f)[0].url, role === 'seller' ? '/api/v1/owner/recognition-intake' : '/api/v1/inventory/intake');
    assert.ok(f.calls.indexOf(answers[0]) < f.calls.indexOf(intakes(f)[0]));
    f.finish(); checks += 1;
  }

  // Leaving the sheet without adding keeps the saved choice on the scan.
  {
    const f = fixture('seller', async url => url.endsWith('/resolve') ? reviewRun() : {});
    await f.scanner.recognise('photo'); const item = f.scanner.items[0];
    f.scanner.openDetails(item); tile(f, 0).click(); f.scanner.closeDetails(); await item.pickChain;   // closing saves it
    assert.deepEqual(JSON.parse(posts(f, '/feedback')[0].body).outcome, 'CONFIRMED_TOP');
    assert.equal(item.selected.catalogue_id, 'card-1'); assert.equal(f.scanner.ready(item), true);
    assert.equal(intakes(f).length, 0);
    f.finish(); checks += 1;
  }

  // Video review 6 Dec 2026: pick, then quickly pick another: one answer, the last; Add sends it once.
  {
    const f = fixture('seller', async url => url.endsWith('/resolve') ? reviewRun()
      : url.endsWith('/feedback') ? {} : {inventory:{inventory_code:'INV-3'}});
    await f.scanner.recognise('photo'); const item = f.scanner.items[0];
    f.scanner.openDetails(item); tile(f, 1).click(); await settle(); tile(f, 2).click(); await settle(); tile(f, 1).click(); await settle();
    assert.equal(posts(f, '/feedback').length, 0, 'nothing is sent while the seller is still choosing');
    await f.scanner.confirmDetails();
    assert.deepEqual(posts(f, '/feedback').map(call => JSON.parse(call.body).selected_catalogue_id), ['card-2'], 'one answer: the last choice');
    assert.equal(JSON.parse(intakes(f)[0].body).selected_catalogue_id, 'card-2');
    f.finish(); checks += 1;
  }

  // Pick, then pick another after the first was sent: both are sent in order (the server keeps the last as current); Add sends neither again.
  {
    const gates = [];
    const f = fixture('seller', async url => {
      if (url.endsWith('/resolve')) return reviewRun();
      if (url.endsWith('/feedback')) return new Promise(resolve => gates.push(resolve));
      return {inventory:{inventory_code:'INV-2'}};
    });
    await f.scanner.recognise('photo'); const item = f.scanner.items[0];
    f.scanner.openDetails(item); tile(f, 1).click(); f.scanner.flushPick(item); await settle();
    tile(f, 2).click(); f.scanner.flushPick(item); await settle();
    assert.equal(posts(f, '/feedback').length, 1, 'One request at a time per scan');
    gates.shift()({}); await settle();
    assert.equal(posts(f, '/feedback').length, 2);
    gates.shift()({}); await item.pickChain;
    assert.deepEqual(posts(f, '/feedback').map(call => JSON.parse(call.body).selected_catalogue_id), ['card-2', 'card-3']);
    assert.equal(item.selected.catalogue_id, 'card-3'); assert.equal(item.pick.state, 'saved');
    await f.scanner.confirmDetails();
    assert.equal(posts(f, '/feedback').length, 2);
    assert.equal(JSON.parse(intakes(f)[0].body).selected_catalogue_id, 'card-3');
    f.finish(); checks += 1;
  }

  // The answer cannot be saved: the card says so with Retry, keeps the choice, and cannot be added until it is saved.
  {
    let offline = true;
    const f = fixture('seller', async url => {
      if (url.endsWith('/resolve')) return reviewRun();
      if (url.endsWith('/feedback')) { if (offline) throw new Error('Offline.'); return {}; }
      return {inventory:{inventory_code:'INV-3'}};
    });
    await f.scanner.recognise('photo'); const item = f.scanner.items[0];
    f.scanner.openDetails(item); tile(f, 1).click(); f.scanner.flushPick(item); await item.pickChain;
    assert.equal(item.pick.state, 'failed');
    assert.equal(f.scanner.edit.selected.catalogue_id, 'card-2', 'The choice stays on screen');
    const notice = f.scanner.details.querySelector('.dr-scan-pick-error');
    assert.equal(notice.textContent, "Couldn't save your choice: Offline.");
    assert.equal(f.scanner.details.querySelector('.dr-scan-pick-retry').textContent, 'Retry');
    assert.equal(f.scanner.details.querySelector('[data-details-save]').disabled, true);
    assert.match(f.scanner.details.querySelector('.dr-scan-detail-message').textContent, /not saved yet/);
    assert.equal(f.scanner.ready(item), false);
    await f.scanner.confirmDetails(); assert.equal(intakes(f).length, 0, 'Nothing is added while the choice is unsaved');
    f.scanner.closeDetails(); f.scanner.showReview();
    assert.match(f.scanner.review.textContent, /Couldn't save your choice: Offline\./);
    await f.scanner.saveAll(); assert.equal(intakes(f).length, 0);
    offline = false;
    f.scanner.review.querySelector('.dr-scan-pick-retry').click(); await item.pickChain;
    assert.equal(item.pick.state, 'saved'); assert.equal(f.scanner.review.querySelector('.dr-scan-pick-error'), null);
    assert.equal(posts(f, '/feedback').length, 2);
    assert.equal(f.scanner.ready(item), true);
    await f.scanner.saveAll(); assert.equal(intakes(f).length, 1); assert.equal(item.status, 'added');
    f.finish(); checks += 1;
  }

  // A card the scanner matched by itself is answered when the seller presses Add (once).
  {
    const f = fixture('seller', async url => url.endsWith('/resolve') ? reviewRun('EXACT_CANDIDATE', [card(1)])
      : url.endsWith('/feedback') ? {} : {inventory:{inventory_code:'INV-4'}});
    await f.scanner.recognise('photo'); const item = f.scanner.items[0];
    assert.equal(item.status, 'matched'); assert.equal(posts(f, '/feedback').length, 0);
    f.scanner.showReview(); await f.scanner.saveAll();
    assert.deepEqual(JSON.parse(posts(f, '/feedback')[0].body), {outcome:'CONFIRMED_TOP',selected_catalogue_id:'card-1',notes:'chosen from scan suggestions'});
    assert.equal(intakes(f).length, 1);
    f.finish(); checks += 1;
  }

  // "None of these": removing a scan with nothing chosen records it; a saved choice is kept and only discarded
  // from the waiting list; a self-matched scan the seller never touched records nothing.
  {
    const f = fixture('seller', async url => url.endsWith('/resolve') ? reviewRun() : {});
    await f.scanner.recognise('photo'); const item = f.scanner.items[0];
    f.scanner.remove(item); await settle();
    assert.deepEqual(JSON.parse(posts(f, '/feedback')[0].body), {outcome:'REJECTED_ALL',selected_catalogue_id:null,notes:'none of these: scan removed'});
    assert.equal(f.scanner.items.length, 0);
    f.finish(); checks += 1;
  }
  {
    const f = fixture('seller', async url => url.endsWith('/resolve') ? reviewRun()
      : url.includes('/products?') ? {items:[],has_more:false} : url.endsWith('/games') ? {items:[]} : {});
    await f.scanner.recognise('photo'); const item = f.scanner.items[0];
    f.scanner.openDetails(item); f.scanner.openSearch();
    const input = f.scanner.details.querySelector('.dr-scan-search-input'); input.value = 'Nothing like it';
    f.scanner.refreshSearch(true); await settle();
    f.scanner.remove(item); await settle();
    assert.equal(JSON.parse(posts(f, '/feedback')[0].body).notes, 'none of these: scan removed after searching');
    f.finish(); checks += 1;
  }
  {
    const f = fixture('seller', async url => url.endsWith('/resolve') ? reviewRun() : {});
    await f.scanner.recognise('photo'); const item = f.scanner.items[0];
    f.scanner.openDetails(item); tile(f, 1).click(); f.scanner.flushPick(item); await item.pickChain;
    f.scanner.remove(item); await settle();
    assert.equal(posts(f, '/feedback').length, 1, 'The saved choice is not replaced by a rejection');
    assert.deepEqual(posts(f, '/discard').map(call => call.url), ['/api/v1/recognition/runs/run-1/discard']);
    f.finish(); checks += 1;
  }
  {
    const f = fixture('seller', async url => url.endsWith('/resolve') ? reviewRun('EXACT_CANDIDATE', [card(1)]) : {});
    await f.scanner.recognise('photo'); f.scanner.remove(f.scanner.items[0]); await settle();
    assert.equal(f.calls.filter(call => call.method === 'POST' && !call.url.endsWith('/resolve')).length, 0);
    f.finish(); checks += 1;
  }
  // Removing still works when the record cannot be written.
  {
    const f = fixture('seller', async url => { if (url.endsWith('/resolve')) return reviewRun(); throw new Error('Offline'); });
    await f.scanner.recognise('photo'); f.scanner.remove(f.scanner.items[0]); await settle();
    assert.equal(f.scanner.items.length, 0);
    f.finish(); checks += 1;
  }

  // The waiting list comes from the server each time, shows the count, and adds only when Add all is pressed.
  for (const role of ['seller', 'founder']) {
    let list = [waitingRow(1), waitingRow(2)];
    const f = fixture(role, async (url, o) => {
      if (url.endsWith('/waiting')) return {items:list,can_discard:true};
      if (o?.headers?.['Idempotency-Key']) { list = list.filter(row => row.feedback_id !== o.headers['Idempotency-Key']); return {inventory:{inventory_code:'INV-W'}}; }
      return {};
    });
    await f.scanner.open(); await settle();
    const boxes = [...f.scanner.dialog.querySelectorAll('.dr-scan-waiting')];
    assert.equal(boxes.length, 2); assert.ok(boxes.every(box => !box.hidden));
    assert.equal(boxes[0].querySelector('.dr-scan-waiting-count').textContent, '2 cards waiting to be added');
    assert.match(boxes[0].querySelector('.dr-scan-waiting-names').textContent, /Waiting card 1, Waiting card 2/);
    assert.equal(intakes(f).length, 0, 'Nothing joins the collection until Add is pressed');
    assert.equal(f.w.localStorage.length, 0); assert.equal(f.w.sessionStorage.length, 0);
    boxes[0].querySelector('.dr-scan-waiting-add').click(); await settle(); await settle();
    assert.equal(f.calls.filter(call => call.url.endsWith('/waiting')).length, 3, 'Read on open, again before adding, and after');
    const added = intakes(f);
    assert.deepEqual(added.map(call => call.headers['Idempotency-Key']), ['00000000-0000-4000-8000-000000000001', '00000000-0000-4000-8000-000000000002']);
    assert.equal(added[0].url, role === 'seller' ? '/api/v1/owner/recognition-intake' : '/api/v1/inventory/intake');
    assert.deepEqual(JSON.parse(added[0].body), role === 'seller'
      ? {condition:null,seal_status:null,grading_company:null,grade:null,certificate_number:null,language:'English',
        recognition_run_id:'wait-run-1',selected_catalogue_id:'wait-card-1'}
      : {condition:null,seal_status:null,grading_company:null,grade:null,certificate_number:null,language:'English',
        catalogue_id:'wait-card-1',identity_confirmed:false,notes:'Recognition run wait-run-1 · confirmed in scanner review'});
    assert.equal(f.afterSaves(), 1);
    assert.equal(boxes[0].querySelector('.dr-scan-waiting-count'), null);
    assert.equal(boxes[0].querySelector('.dr-scan-waiting-message').textContent, '2 added to your collection.');
    f.finish(); checks += 1;
  }

  // Another tab already added one: the list read just before adding is the truth.
  {
    let reads = 0;
    const f = fixture('seller', async (url, o) => {
      if (url.endsWith('/waiting')) { reads += 1; return {items: reads === 1 ? [waitingRow(1), waitingRow(2)] : reads === 2 ? [waitingRow(2)] : [],can_discard:true}; }
      return o?.headers?.['Idempotency-Key'] ? {inventory:{inventory_code:'INV-W'}} : {};
    });
    await f.scanner.open(); await settle();
    assert.equal(f.scanner.find('.dr-scan-waiting-count').textContent, '2 cards waiting to be added');
    await f.scanner.addWaiting();
    assert.deepEqual(intakes(f).map(call => JSON.parse(call.body).recognition_run_id), ['wait-run-2']);
    f.finish(); checks += 1;
  }

  // A refused add is reported and the card stays on the list.
  {
    const f = fixture('seller', async (url, o) => {
      if (url.endsWith('/waiting')) return {items:[waitingRow(1)],can_discard:true};
      if (o?.headers?.['Idempotency-Key']) throw Object.assign(new Error('A rejected recognition candidate cannot be added'), {status:422});
      return {};
    });
    await f.scanner.open(); await settle(); await f.scanner.addWaiting();
    assert.equal(f.scanner.find('.dr-scan-waiting-count').textContent, '1 card waiting to be added');
    assert.equal(f.scanner.find('.dr-scan-waiting-message').textContent, '0 added to your collection. 1 not added: A rejected recognition candidate cannot be added.');
    assert.equal(f.afterSaves(), 0);
    f.finish(); checks += 1;
  }

  // Discard asks once more, then tells the server; nothing is added.
  {
    let list = [waitingRow(1), waitingRow(2), waitingRow(3), waitingRow(4)];
    const f = fixture('seller', async url => {
      if (url.endsWith('/waiting')) return {items:list,can_discard:true};
      if (url.endsWith('/discard')) { list = list.filter(row => !url.includes(row.run_id)); return {discarded:true}; }
      return {};
    });
    await f.scanner.open(); await settle();
    const box = f.scanner.find('.dr-scan-waiting');
    assert.match(box.querySelector('.dr-scan-waiting-names').textContent, /and 1 more$/);
    box.querySelector('.dr-scan-waiting-discard').click();
    assert.equal(posts(f, '/discard').length, 0, 'The first press only asks');
    box.querySelector('.dr-scan-waiting-keep').click(); assert.ok(box.querySelector('.dr-scan-waiting-discard'));
    box.querySelector('.dr-scan-waiting-discard').click(); box.querySelector('.dr-scan-waiting-discard-yes').click(); await settle(); await settle();
    assert.deepEqual(posts(f, '/discard').map(call => call.url), [1, 2, 3, 4].map(n => '/api/v1/recognition/runs/wait-run-' + n + '/discard'));
    assert.equal(intakes(f).length, 0);
    assert.equal(box.querySelector('.dr-scan-waiting-message').textContent, '4 discarded. Nothing was added.');
    assert.equal(box.querySelector('.dr-scan-waiting-count'), null);
    f.finish(); checks += 1;
  }

  // Before the database update Discard is not offered; a scan in this session is not listed twice; an
  // unavailable list never stops the scanner.
  {
    const f = fixture('seller', async url => url.endsWith('/waiting') ? {items:[waitingRow(1), {...waitingRow(2), run_id:'run-1'}],can_discard:false}
      : url.endsWith('/resolve') ? reviewRun() : {});
    await f.scanner.open(); await settle();
    assert.equal(f.scanner.find('.dr-scan-waiting-discard'), null);
    assert.equal(f.scanner.find('.dr-scan-waiting-count').textContent, '2 cards waiting to be added');
    await f.scanner.recognise('photo'); f.scanner.renderWaiting();
    assert.equal(f.scanner.find('.dr-scan-waiting-count').textContent, '1 card waiting to be added');
    f.finish(); checks += 1;
  }
  {
    const f = fixture('seller', async url => { if (url.endsWith('/waiting')) throw new Error('Offline'); return reviewRun(); });
    await f.scanner.open(); await settle();
    assert.ok([...f.scanner.dialog.querySelectorAll('.dr-scan-waiting')].every(box => box.hidden));
    await f.scanner.recognise('photo'); assert.equal(f.scanner.items.length, 1);
    f.finish(); checks += 1;
  }

  // A slab reading has its own scan row: its suggestions are sent with that row, and its choice is recorded
  // against it. A failed record never holds the slab back.
  for (const failing of [false, true]) {
    const f = fixture('seller', async url => {
      if (url.endsWith('/grading-certificates/scan')) return {recognition_run_id:'slab-run-1',normalized_provider:'PSA',
        normalized_certificate:'12345678',normalized_grade:'10',conflicts:[],
        observation:{grader:'PSA',certificate_number:'12345678',grade:'10',card_name:'Eevee',card_number:'078',set_name:'SV5a',language:'Japanese'},
        catalogue_label:{card_name:'Eevee',card_number:'078',set_name:'SV5a',language:'Japanese'},catalogue_search_seed:'078'};
      if (url.includes('/slab-suggestions?')) return {items:[
        {key:'c:eevee',catalogue_id:'eevee-jp',source_kind:'CATALOGUE',name:'Eevee',card_number:'078',language:'Japanese',product_type:'CARD'},
        {key:'r:eevee2',source_kind:'REFERENCE',provider:'TCGdex',provider_id:'SV5a-078',system_code:'POKEMON_TCG',name:'Eevee',card_number:'078',language:'Japanese',product_type:'CARD'}]};
      if (url.endsWith('/feedback')) { if (failing) throw new Error('Offline'); return {}; }
      if (url.endsWith('/catalogue-browser/select')) return {catalogue_id:'eevee-ref'};
      return {inventory:{inventory_code:'INV-SLAB'}};
    });
    f.scanner.setMode('GRADED');
    await f.scanner.recognise('data:image/jpeg;base64,AA=='); const item = f.scanner.items[0];
    assert.equal(item.slabRunId, 'slab-run-1'); assert.equal(item.selected, null, 'A slab is never chosen for the seller');
    const suggestions = f.calls.find(call => call.url.includes('/slab-suggestions?'));
    assert.match(suggestions.url, /run_id=slab-run-1/);
    f.scanner.openDetails(item); tile(f, 1).click(); f.scanner.flushPick(item); await item.pickChain;
    assert.deepEqual(f.calls.filter(call => call.method === 'POST').map(call => call.url).slice(1),
      ['/api/v1/catalogue-browser/select', '/api/v1/recognition/runs/slab-run-1/feedback']);
    assert.deepEqual(JSON.parse(posts(f, '/feedback')[0].body), {outcome:'CORRECTED_BY_SEARCH',selected_catalogue_id:'eevee-ref',notes:'chosen from scan suggestions'});
    assert.equal(item.pick.state, failing ? 'failed' : 'saved');
    assert.equal(item.status, 'unresolved', 'Slab review is still required: grade and certificate are confirmed by the seller');
    if (failing) assert.match(f.scanner.details.querySelector('.dr-scan-pick-error').textContent, /Couldn't save your choice: Offline\./);
    assert.equal(f.scanner.details.querySelector('[data-details-save]').disabled, false);
    await f.scanner.confirmDetails();
    assert.equal(item.status, 'added');
    assert.equal(intakes(f)[0].url, '/api/v1/owner/graded-certificate-intake');
    assert.equal(JSON.parse(intakes(f)[0].body).selected_catalogue_id, 'eevee-ref');
    assert.equal(posts(f, '/feedback').length, failing ? 2 : 1, failing ? 'Tried once more at Add, never blocking' : 'Not sent again');
    f.finish(); checks += 1;
  }

  console.log('Scanner picks: ' + checks + ' pick-saved-at-once, retry, removal, waiting-list and slab scenarios passed.');
})().catch(error => { console.error(error); process.exit(1); });
