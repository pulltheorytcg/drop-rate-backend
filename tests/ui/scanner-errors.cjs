/* Plan 17 WP-D: the scanner never sits silent. In the owner's 29 Nov 2026
   phone test, failed slab scans kept saying "Reading slab label…" for minutes,
   a sealed tin stayed on "Photo captured…", and "5 pending" counted finished
   scans. Every tile must end with a result or a reason and a next step. */
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const source = fs.readFileSync(path.join(__dirname, '../../backend/app/static/scanner-flow.js'), 'utf8');
const priceSource = fs.readFileSync(path.join(__dirname, '../../backend/app/static/reference-value-display.js'), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));
const PHOTO = 'data:image/jpeg;base64,AA==';
let checks = 0;

function fixture(request, options = {}) {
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
  const scanner = new w.DropRateScanner.Scanner({role:'seller', session: () => session.value,
    request: async (url, opts) => { calls.push({url,...opts}); return request(url, opts); },
    afterSave: async () => {}, viewInventory: () => {}, ...options});
  const strip = () => scanner.find('.dr-scan-strip').textContent;
  const total = () => scanner.find('.dr-scan-total').textContent;
  return {w, scanner, calls, session, strip, total, finish: () => { scanner.destroy(); w.close(); }};
}

const card = (overrides = {}) => ({run:{id:'run-1',decision:'EXACT_CANDIDATE',top_catalogue_id:'card-1'}, candidates:[{
  id:'candidate-1',catalogue_id:'card-1',rank:1,source_kind:'CATALOGUE',market_value_minor:1500,
  candidate_snapshot:{name:'Card one',game:'One Piece',card_number:'OP11-118',language:'English',product_type:'CARD'}}], ...overrides});

(async () => {
  // A slab whose reading fails says so, and offers the certificate route.
  {
    const f = fixture(async url => { if (url.endsWith('/grading-certificates/scan')) throw new Error('Graded slab recognition provider is unavailable'); return {}; });
    const s = f.scanner; s.mode = 'GRADED';
    await s.recognise(PHOTO); await tick();
    const item = s.items[0];
    assert.equal(item.status, 'unresolved'); assert.equal(item.failed, true);
    assert.equal(item.guess, 'Couldn’t read this slab');
    assert.doesNotMatch(f.strip(), /Reading slab label/);
    assert.match(f.strip(), /Couldn’t read this slab/);
    assert.match(f.strip(), /Tap to enter certificate/);
    assert.equal(item.error, 'Graded slab recognition provider is unavailable');
    assert.equal(s.find('[data-action="certificate"]').disabled, false);
    assert.equal(s.inFlight, 0);
    f.finish(); checks++;
  }
  // "Enter certificate" stays usable while another scan is still being read.
  {
    let release; const hold = new Promise(resolve => { release = resolve; });
    const f = fixture(async url => { if (url.endsWith('/grading-certificates/scan')) { await hold; throw new Error('late'); } return {}; });
    const s = f.scanner; s.mode = 'GRADED';
    const pending = s.recognise(PHOTO); await tick();
    assert.equal(s.items[0].status, 'processing');
    assert.match(f.strip(), /Reading slab label/);
    assert.equal(s.find('[data-action="certificate"]').disabled, false, 'certificate entry must not wait for other scans');
    assert.match(f.total(), /1 reading/);
    release(); await pending; await tick();
    assert.doesNotMatch(f.strip(), /Reading slab label/);
    f.finish(); checks++;
  }
  // A card or sealed scan that fails ends with a reason and "Tap to retry".
  for (const mode of ['RAW', 'SEALED']) {
    const f = fixture(async url => { if (url.endsWith('/recognition/resolve')) throw new Error('That took too long. Please try again.'); return {}; });
    const s = f.scanner; s.mode = mode;
    await s.recognise(PHOTO); await tick();
    const item = s.items[0];
    assert.equal(item.status, 'unresolved'); assert.equal(item.failed, true);
    assert.doesNotMatch(f.strip(), /Photo captured/);
    assert.match(f.strip(), /Recognition failed/); assert.match(f.strip(), /Tap to retry/);
    assert.equal(item.error, 'That took too long. Please try again.');
    f.finish(); checks++;
  }
  // If the session is lost mid-scan the tile still settles: never "processing" for ever.
  {
    const f = fixture(async () => ({}));
    const s = f.scanner;
    let release; const hold = new Promise(resolve => { release = resolve; });
    s.options.request = async () => { await hold; return card(); };
    const pending = s.recognise(PHOTO); await tick();
    assert.equal(s.items[0].status, 'processing');
    f.session.value = {access_token:'other', user:{id:'account-b'}};   // account changed while the request was out
    release(); await pending; await tick();
    assert.equal(s.items[0].status, 'unresolved');
    assert.equal(s.items[0].failed, true);
    assert.match(s.items[0].error, /Your account changed|interrupted/);
    assert.equal(s.inFlight, 0);
    f.finish(); checks++;
  }
  // A comic that cannot be read says so; it is not labelled "Review publisher cover".
  {
    const f = fixture(async url => { if (url.endsWith('/owner/books/recognize')) throw new Error('Book scan could not finish'); return {}; });
    const s = f.scanner; s.mode = 'COMIC';
    await s.recognise(PHOTO); await tick();
    assert.match(f.strip(), /Couldn’t read this book/);
    assert.match(f.strip(), /Tap to retry/);
    assert.doesNotMatch(f.strip(), /Review publisher cover/);
    f.finish(); checks++;
  }
  // The counter says what is happening: read / queued / to check, never a bare "pending".
  {
    const f = fixture(async () => card({run:{id:'run-2',decision:'NEEDS_REVIEW',top_catalogue_id:null}}));
    const s = f.scanner;
    await s.recognise(PHOTO); await tick();
    assert.match(f.total(), /1 to check/);
    assert.doesNotMatch(f.total(), /pending/);
    f.finish(); checks++;
  }
  // A clean exact match needs no "to check" once its condition is set.
  {
    const f = fixture(async () => card());
    const s = f.scanner;
    await s.recognise(PHOTO); await tick();
    s.items[0].condition = 'Near Mint'; s.render();
    // Task 17c: the counter always says all three numbers from the queue.
    assert.equal(f.total(), '0 reading · 0 to check · 1 ready · £15.00');
    assert.doesNotMatch(f.total(), /pending|Total/);
    f.finish(); checks++;
  }
  // The owner's own photo is never presented as a reference picture.
  {
    const f = fixture(async () => card());
    const s = f.scanner; await s.recognise(PHOTO); await tick();
    const wrap = s.thumb(s.items[0], 'dr-scan-thumb', {source_kind:'CATALOGUE', candidate_snapshot:{name:'No art'}});
    assert.equal(wrap.querySelector('.dr-scan-capture-label').textContent, 'Your photo · no reference picture');
    assert.equal(wrap.querySelector('.dr-scan-capture-label').hidden, false);
    f.finish(); checks++;
  }
  await tick();
  console.log('Scanner errors: ' + checks + ' failed-scan, counter and reference-picture scenarios passed.');
})().catch(error => { console.error(error); process.exitCode = 1; });
