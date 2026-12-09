// Scan bench (owner, 9 Dec 2026: "some of the right cards don't even show up, some just show up as a black rectangle,
// finishes aren't always correct"). A card's other versions are offered and can be picked (catalogue card or library
// printing); a picture that fails says so and can be retried, never an empty black box; a finish line shows only a
// real finish, and a stored "finish" that is really a version joins the version line.
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const source = fs.readFileSync(path.join(__dirname, '../../backend/app/static/founder-scan-bench.js'), 'utf8');
const tick = async (n = 4) => { for (let i = 0; i < n; i++) await new Promise(resolve => setTimeout(resolve, 3)); };

(async () => {
  const dom = new JSDOM(`<head></head><body><div id="business-content"><section class="founder-control-groups"></section></div></body>`,
    {url: 'https://example.test/owner#founders', runScripts: 'outside-only', pretendToBeVisual: true});
  const w = dom.window;
  const calls = [], fetches = [];
  const failing = new Set(['/api/v1/founder/scan-bench/candidate-image/rA/c2']);
  w.eval(`var state = {session: {access_token: "founder-token"}};
          var apiRequest = async (url, options = {}) => window.__api(url, options);`);
  const fastTimeout = w.setTimeout.bind(w);
  w.setTimeout = (fn, ms) => fastTimeout(fn, ms >= 1000 && ms < 5000 ? 0 : ms);
  w.URL.createObjectURL = () => `blob:x${fetches.length}`;
  w.URL.revokeObjectURL = () => {};
  w.fetch = async url => { fetches.push(url); return failing.has(url) ? {ok: false, status: 502} : {ok: true, blob: async () => new w.Blob(['x'])}; };
  const ref = {provider: 'Punk Records', system_code: 'ONE_PIECE_CARD_GAME', language: 'English', provider_id: 'OP01-024_p2'};
  const queue = [{run_id: 'rA', queue_reason: 'UNLABELLED', photo_url: '/api/v1/founder/scan-bench/photo/rA', cards: [
    {game: 'One Piece', card_number: 'OP01-024', name: 'Luffy', printings: [
      {candidate_id: 'c1', pkey: 'c1', set_code: 'OP01', set_name: 'Romance Dawn', language: 'English', finish: 'Foil',
       printing_label: 'Base', image_url: '/api/v1/founder/scan-bench/candidate-image/rA/c1'},
      {candidate_id: 'c2', pkey: 'c2', set_code: 'OP01', set_name: 'Romance Dawn', language: 'English', finish: 'Alternate Art',
       printing_label: 'Parallel', image_url: '/api/v1/founder/scan-bench/candidate-image/rA/c2'},
      {candidate_id: null, pkey: 'catalogue:cat9', catalogue_id: 'cat9', from_versions: true, set_name: 'Promotion card',
       language: 'English', printing_label: 'Promo', image_url: '/api/v1/catalogue-browser/reference-image?provider=x&provider_id=p9'},
      {candidate_id: null, pkey: `reference:${ref.provider}|${ref.system_code}|${ref.language}|${ref.provider_id}`, reference: ref,
       from_versions: true, set_name: 'Premium Booster', language: 'English', printing_label: 'Alt art',
       image_url: '/api/v1/catalogue-browser/reference-image?provider=Punk+Records&provider_id=OP01-024_p2'}]}]}];
  w.__api = async (url, options) => {
    const body = options && options.body ? JSON.parse(options.body) : null;
    calls.push([url, body]);
    if (url.startsWith('/api/v1/founder/scan-bench/queue?')) {
      const skip = decodeURIComponent(url.split('skip=')[1] || '').split(',');
      const open = queue.filter(q => !skip.includes(q.run_id));
      return {items: open, remaining: open.length, remaining_by_group: {UNLABELLED: open.length}, done: 0, labelled: {}, disputed: 0, blind: true};
    }
    if (url === '/api/v1/founder/scan-bench/label') return {label_id: 'L1'};
    throw new Error(`unexpected ${url}`);
  };
  w.eval(source);
  const doc = w.document;
  doc.dispatchEvent(new w.CustomEvent('hub:founder-access', {detail: {allowed: true}}));
  const panel = doc.querySelector('[aria-label="Scan bench labelling"]');
  const bench = doc.querySelector('.dr-bench[aria-label="Scan bench"]');
  [...panel.querySelectorAll('button')].find(b => b.textContent === 'Open scan bench').click();
  await tick(12);

  // One card with four versions: straight to "Which version?". The other versions' pictures come through our proxy.
  const tiles = () => [...bench.querySelectorAll('.dr-bench-version')];
  assert.equal(tiles().length, 4);
  assert.ok(fetches.includes('/api/v1/catalogue-browser/reference-image?provider=Punk+Records&provider_id=OP01-024_p2'));
  // The failing picture: tried three times (two retries), then it says so: never an empty box.
  await tick(20);
  assert.equal(fetches.filter(f => f === '/api/v1/founder/scan-bench/candidate-image/rA/c2').length, 3);
  const failed = tiles()[1].querySelector('.dr-bench-picfail');
  assert.ok(failed && /didn't load/.test(failed.textContent), 'a failed picture says so');
  assert.equal(tiles()[0].querySelector('img.dr-bench-pic').getAttribute('src').startsWith('blob:'), true);
  // Tap to retry: fetched again (and it loads this time).
  failing.clear();
  failed.click();
  await tick(12);
  assert.ok(tiles()[1].querySelector('img.dr-bench-pic'), 'the retried picture is shown');
  assert.equal(bench.querySelectorAll('.dr-bench-picfail').length, 0);
  // Finish: "Foil" is a finish; "Alternate Art" is not, and joins the version line.
  const facts = tile => [...tile.querySelectorAll('.dr-bench-fact')].map(f => f.textContent);
  assert.ok(facts(tiles()[0]).includes('Foil'));
  assert.ok(facts(tiles()[1])[0].includes('Alternate Art') && !facts(tiles()[1]).includes('Alternate Art'));
  assert.ok(!facts(tiles()[2]).some(f => /Finish not known/.test(f)));
  // Picking another version that is only in the card library: saved as a VERSIONS pick naming that printing.
  tiles()[3].querySelector('.dr-bench-this').click();
  await tick(6);
  const label = calls.filter(c => c[0] === '/api/v1/founder/scan-bench/label').at(-1)[1];
  assert.deepEqual({level: label.level, picked_from: label.picked_from, reference: label.reference},
    {level: 'PRINTING', picked_from: 'VERSIONS', reference: ref});
  assert.equal(label.candidate_id, undefined);
  console.log('founder-scan-bench-versions: ok');
  process.exit(0);
})().catch(error => { console.error(error); process.exit(1); });
