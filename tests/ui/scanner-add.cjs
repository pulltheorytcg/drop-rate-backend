/* Plan 17 WP-E: "Add to collection" answers as soon as the item is saved.
   In the owner's 29 Nov 2026 phone test the button sat on "Adding…" for
   nearly two minutes because it waited for the photo upload. The item is now
   "Added" when its save returns; the photo follows in the background with its
   own status and retry, and never causes a second save. */
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const source = fs.readFileSync(path.join(__dirname, '../../backend/app/static/scanner-flow.js'), 'utf8');
const priceSource = fs.readFileSync(path.join(__dirname, '../../backend/app/static/reference-value-display.js'), 'utf8');
const photoSource = fs.readFileSync(path.join(__dirname, '../../backend/app/static/scan-photos.js'), 'utf8');
const recognitionSource = fs.readFileSync(path.join(__dirname, '../../backend/app/static/owner-recognition.js'), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));
const PHOTO = 'data:image/jpeg;base64,AA==';
let checks = 0;

const card = () => ({run:{id:'run-1',decision:'EXACT_CANDIDATE',top_catalogue_id:'card-1'}, candidates:[{
  id:'candidate-1',catalogue_id:'card-1',rank:1,source_kind:'CATALOGUE',market_value_minor:1500,
  candidate_snapshot:{name:'Card one',game:'One Piece',card_number:'OP11-118',language:'English',product_type:'CARD'}}]});

function fixture({attach, intake} = {}) {
  const dom = new JSDOM('<button id="launch">Scan</button>', {url:'https://example.test', runScripts:'outside-only', pretendToBeVisual:true});
  const w = dom.window;
  w.HTMLDialogElement.prototype.showModal = function(){ this.open = true; };
  w.HTMLDialogElement.prototype.close = function(){ this.open = false; };
  w.HTMLMediaElement.prototype.play = async () => {};
  w.URL.createObjectURL = () => 'blob:preview';
  w.URL.revokeObjectURL = () => {};
  w.fetch = async () => ({ok:false});
  const photoCalls = [];
  // The real photo module, with only the network step (attach) replaced.
  w.eval(photoSource);
  w.DropRateScanPhotos = {...w.DropRateScanPhotos,
    attach: async options => { photoCalls.push(options); return attach ? attach(options) : {complete: true, saved: 1, failed: [], items: []}; }};
  w.eval(priceSource); w.eval(source);
  const session = {value:{access_token:'test-token',user:{id:'account-a'}}};
  const calls = [];
  let refreshed = 0;
  const scanner = new w.DropRateScanner.Scanner({role:'seller', session: () => session.value,
    request: async (url, options = {}) => {
      calls.push({url, ...options});
      if (url.endsWith('/recognition/resolve')) return card();
      if (url.endsWith('/feedback')) return {};
      if (url.endsWith('/owner/recognition-intake')) return intake ? intake(options) : {inventory:{id:'inv-1',inventory_code:'INV-1',version:1}};
      return {};
    },
    afterSave: async () => { refreshed += 1; }, viewInventory: () => {}});
  const message = () => scanner.find('.dr-scan-save-message').textContent;
  const saves = () => calls.filter(call => call.url.endsWith('/owner/recognition-intake'));
  return {w, scanner, calls, photoCalls, message, saves, refreshed: () => refreshed,
    finish: () => { scanner.destroy(); w.close(); }};
}

async function ready(scanner) {
  await scanner.recognise(PHOTO); await tick();
  const item = scanner.items[0]; item.condition = 'Near Mint'; item.quantity = 1;
  scanner.showReview?.();
  return item;
}

(async () => {
  // "Added" is shown while the photo is still uploading; the photo finishes later.
  {
    let release; const hold = new Promise(resolve => { release = resolve; });
    const f = fixture({attach: async () => { await hold; return {complete: true, saved: 1, failed: [], items: []}; }});
    const s = f.scanner, item = await ready(s);
    const saving = s.saveAll();
    for (let i = 0; i < 6; i += 1) await tick();
    assert.equal(item.status, 'added', 'the item is Added as soon as its save returns');
    assert.equal(s.saving, false, 'the Add button is free again before the photo finishes');
    assert.equal(item.photoUploading, true);
    assert.match(f.message(), /1 added to your collection/);
    assert.match(f.message(), /Its photo is uploading\./);
    assert.equal(f.refreshed(), 1, 'the collection refreshes without waiting for the photo');
    assert.equal(f.saves().length, 1);
    assert.match(s.find('.dr-scan-review')?.textContent || '', /Photo uploading/);
    release(); await saving; await tick();
    assert.equal(item.photoUploading, false); assert.equal(item.photoPending, false);
    assert.equal(item.photo, null, 'the temporary scan bytes are released once the photo is saved');
    assert.match(f.message(), /Photo saved for review\./);
    assert.doesNotMatch(f.message(), /uploading/);
    assert.equal(f.photoCalls.length, 1);
    f.finish(); checks++;
  }
  // A failed photo never becomes a second save; it gets its own retry.
  {
    let attempts = 0;
    const f = fixture({attach: async () => { attempts += 1;
      if (attempts === 1) return {complete: false, saved: 0, failed: [{side:'FRONT', message:'Photo upload interrupted. Retry this photo.'}], items: []};
      return {complete: true, saved: 1, failed: [], items: []}; }});
    const s = f.scanner, item = await ready(s);
    await s.saveAll(); await tick();
    assert.equal(item.status, 'added'); assert.equal(item.photoPending, true); assert.equal(item.photoUploading, false);
    assert.ok(item.photo, 'the photo is kept for the retry');
    assert.match(f.message(), /1 photo needs retrying; the items are already saved\./);
    assert.equal(f.saves().length, 1);
    await s.retryScanPhoto(item); await tick();
    assert.equal(item.photoPending, false);
    assert.equal(f.saves().length, 1, 'retrying the photo never re-sends the item');
    assert.equal(attempts, 2);
    f.finish(); checks++;
  }
  // A photo that throws is handled the same way.
  {
    const f = fixture({attach: async () => { throw new Error('The photo upload took too long. Retry the photo; the item is already saved.'); }});
    const s = f.scanner, item = await ready(s);
    await s.saveAll(); await tick();
    assert.equal(item.status, 'added'); assert.equal(item.photoPending, true);
    assert.match(item.photoError, /took too long/);
    assert.equal(s.saving, false);
    f.finish(); checks++;
  }
  // A failed save is still a failed save: nothing is marked Added and no photo is sent.
  {
    const f = fixture({intake: () => { throw new Error('Drop Rate is busy right now. Please try again in a moment.'); }});
    const s = f.scanner, item = await ready(s);
    await s.saveAll(); await tick();
    assert.equal(item.status, 'save-error');
    assert.match(item.error, /busy right now/);
    assert.equal(f.photoCalls.length, 0);
    assert.match(f.message(), /Retry the remaining saves/);
    f.finish(); checks++;
  }
  // 3 Dec 2026 video review: a save the server refused shows its own reason and
  // can be removed; one that may have saved stays locked; a retry after a
  // success never sends that save again.
  {
    const refused = Object.assign(new Error('A rejected recognition candidate cannot be added'), {status: 422});
    let attempts = 0;
    const f = fixture({intake: () => { attempts += 1; if (attempts === 1) throw refused; return {inventory:{id:'inv-2',inventory_code:'INV-2',version:1}}; }});
    const s = f.scanner, item = await ready(s);
    await s.saveAll(); await tick();
    assert.equal(item.status, 'save-error');
    assert.equal(item.error, 'Not added: A rejected recognition candidate cannot be added Remove this scan, or search for the right card.');
    assert.match(f.message(), /0 added · 1 not added: the reason is shown on that item/);
    assert.equal(s.removable(item), true, 'a refused save can be removed');
    // Retrying the same locked request succeeds once and is never sent again.
    await s.saveAll(); await tick();
    assert.equal(item.status, 'added'); assert.equal(f.saves().length, 2);
    await s.saveAll(); await tick();
    assert.equal(f.saves().length, 2, 'no second copy after a successful retry');
    f.finish(); checks++;
  }
  {
    const slow = Object.assign(new Error('The save is taking too long. Retry to check this same request.'), {status: undefined});
    const f = fixture({intake: () => { throw slow; }});
    const s = f.scanner, item = await ready(s);
    await s.saveAll(); await tick();
    assert.equal(item.status, 'save-error'); assert.equal(item.saveRefused, false);
    assert.equal(s.removable(item), false, 'a save that may have happened stays locked');
    f.finish(); checks++;
  }
  {
    const f = fixture({intake: () => { throw Object.assign(new Error('Recognition run was not found for this seller'), {status: 404}); }});
    const s = f.scanner, item = await ready(s);
    await s.saveAll(); await tick();
    assert.equal(s.removable(item), true);
    s.remove(item);
    assert.equal(s.items.length, 0, 'the refused scan is gone from the queue');
    f.finish(); checks++;
  }
  // Save and photo requests carry an abort signal (their own time limits).
  {
    const f = fixture({attach: async options => { await options.request('/api/v1/owner/inventory/inv-1/photos/refresh', {method:'POST'}); return {complete: true, saved: 1, failed: [], items: []}; }});
    const s = f.scanner; await ready(s);
    await s.saveAll(); await tick();
    const limited = f.calls.filter(call => /feedback$|recognition-intake$|photos\/refresh$/.test(call.url));
    assert.equal(limited.length, 3);
    assert.ok(limited.every(call => call.signal && typeof call.signal.aborted === 'boolean'));
    assert.match(source, /SAVE_TIMEOUT_MS = 25000, PHOTO_TIMEOUT_MS = 90000/);
    f.finish(); checks++;
  }
  // The scanner refreshes its sign-in through the page's single shared refresh.
  {
    assert.match(recognitionSource, /window\.PullTheoryHubSession\.refresh\(\(\) => authRequest\("\/token\?grant_type=refresh_token"/);
    assert.match(recognitionSource, /return refreshed\?\.access_token \? refreshed : state\.session;/);
    checks++;
  }
  await tick();
  console.log('Scanner add: ' + checks + ' save-then-photo, retry, failure and time-limit scenarios passed.');
})().catch(error => { console.error(error); process.exitCode = 1; });
