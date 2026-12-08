// Founders: scan bench labelling page (Plan 25 D2, 8 Dec 2026). Founder only, blind, phone first.
// A tap moves to the next scan before the save returns; saves retry; Back replaces the last label
// (never edits it); keys work; the photo is fetched with the founder's sign-in, never linked.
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
  const calls = [], photoFetches = [];
  let labelGate = null, failNextLabel = 0, labelCount = 0;
  w.eval(`var state = {session: {access_token: "founder-token"}};
          var apiRequest = async (url, options = {}) => window.__api(url, options);`);
  const fastTimeout = w.setTimeout.bind(w);
  w.setTimeout = (fn, ms) => fastTimeout(fn, ms >= 1000 ? 0 : ms);
  w.URL.createObjectURL = () => `blob:photo-${photoFetches.length}`;
  w.URL.revokeObjectURL = () => {};
  w.fetch = async (url, options) => { photoFetches.push([url, options]); return {ok: true, blob: async () => new w.Blob(['x'])}; };
  const item = (id, cards) => ({run_id: id, queue_reason: id === 'r3' ? 'RANK_BUG_8DEC' : 'UNLABELLED',
    photo_url: `/api/v1/founder/scan-bench/photo/${id}`, cards});
  const queue = [
    item('r1', [{game: 'One Piece', card_number: 'OP01-024', name: 'Luffy <b>x</b>', printings: [
      {candidate_id: 'c1', set_name: 'Romance Dawn', version: 'Parallel', rarity: 'SR', language: 'EN', image_url: '/api/v1/founder/scan-bench/candidate-image/r1/c1'},
      {candidate_id: 'c2', set_name: 'Romance Dawn', version: null, rarity: 'SR', language: 'EN', image_url: 'javascript:alert(1)'}]}]),
    item('r2', []),
    item('r3', [{game: 'One Piece', card_number: 'OP02-001', name: 'Zoro', printings: [
      {candidate_id: 'c9', set_name: 'Paramount War', version: null, rarity: 'L', language: 'EN', image_url: null}]}]),
  ];
  const two = item('r1b', [
    {game: 'One Piece', card_number: 'OP05-067', name: 'Usopp', printings: [{candidate_id: 'u1', set_name: 'OP-05', image_url: null}]},
    {game: 'One Piece', card_number: 'OP05-068', name: 'Nami', printings: [{candidate_id: 'n1', set_name: 'OP-05', image_url: null}]}]);
  queue.splice(1, 0, two);
  w.__api = async (url, options) => {
    const body = options && options.body ? JSON.parse(options.body) : null;
    calls.push([url, body]);
    if (url.startsWith('/api/v1/founder/scan-bench/queue?')) {
      const skip = decodeURIComponent(url.split('skip=')[1] || '').split(',');
      const items = queue.filter(q => !skip.includes(q.run_id)).slice(0, 3);
      return {items, remaining: items.length, remaining_by_group: {UNLABELLED: 218, RANK_BUG_8DEC: 23},
              labelled: {}, disputed: 0, blind: true};
    }
    if (url === '/api/v1/founder/scan-bench/label') {
      if (failNextLabel > 0) { failNextLabel -= 1; throw new Error('network down'); }
      if (labelGate) await labelGate.promise;
      labelCount += 1;
      return {label_id: `L${labelCount}`, labelled_at: '2026-12-08T12:00:00Z'};
    }
    if (url.startsWith('/api/v1/catalogue/search')) return {items: [{id: 'cat1', card_number: 'OP01-024', name: 'Luffy', set_name: 'Promo', language: 'EN'}]};
    throw new Error(`unexpected ${url}`);
  };
  const gate = () => { let release; const promise = new Promise(r => { release = r; }); return {promise, release}; };
  w.eval(source);
  const doc = w.document;
  assert.equal(doc.querySelector('[aria-label="Scan bench labelling"]'), null, 'nothing before founder access');
  doc.dispatchEvent(new w.CustomEvent('hub:founder-access', {detail: {allowed: true}}));
  const panel = doc.querySelector('[aria-label="Scan bench labelling"]');
  assert.ok(panel && !panel.hidden);
  assert.equal(calls.length, 0, 'loads only on request');
  const bench = doc.querySelector('.dr-bench');
  [...panel.querySelectorAll('button')].find(b => b.textContent === 'Open scan bench').click();
  await tick(8);
  assert.ok(!bench.hidden);
  assert.match(calls[0][0], /^\/api\/v1\/founder\/scan-bench\/queue\?limit=3&skip=/);
  // The photo is fetched with the founder's sign-in and shown from memory, never as a link.
  assert.deepEqual(JSON.parse(JSON.stringify(photoFetches[0])), ['/api/v1/founder/scan-bench/photo/r1',
    {headers: {Authorization: 'Bearer founder-token'}, cache: 'no-store'}]);
  assert.ok(photoFetches.filter(f => f[0].includes('/photo/')).length >= 3, 'the next scans are fetched ahead');
  // The count is explained: never-labelled scans first.
  assert.ok(bench.textContent.includes('Left: 218 never labelled · 23 8 Dec rechecks. Never-labelled scans come first.'));
  // Stock pictures come through our own image proxy with the founder's sign-in; other links are never loaded.
  assert.ok(photoFetches.some(f => f[0] === '/api/v1/founder/scan-bench/candidate-image/r1/c1'));
  assert.ok(!photoFetches.some(f => /javascript:/.test(f[0])));
  const photo = () => bench.querySelector('.dr-bench-photo');
  assert.match(photo().getAttribute('src'), /^blob:/);
  // Blind and neutral: text only, no rank or score, nothing pre-selected.
  const text = bench.textContent;
  assert.ok(!/rank|score|top pick|suggest/i.test(text), text);
  assert.equal(bench.querySelector('.dr-bench-card b + b'), null);
  assert.ok(text.includes('Luffy <b>x</b>') && text.includes('OP01-024 · Romance Dawn'), 'values are text, never HTML');
  assert.ok(text.includes('Parallel · EN · finish not known'), 'version, language and finish on each tile');
  const pics = [...bench.querySelectorAll('.dr-bench-tile img')];
  assert.equal(pics.length, 2);
  assert.match(pics[0].getAttribute('src') || '', /^blob:/, 'the proxied picture is shown from memory');
  assert.equal(pics[1].getAttribute('src'), null, 'a non-proxy link is never loaded');
  // The four choices sit in the always-visible bar.
  assert.deepEqual([...bench.querySelectorAll('.dr-bench-bar button')].map(b => b.textContent),
    ['Right card, printing unsure', 'Not in our catalogue', "Can't tell", 'Search']);
  // No style element or style attribute anywhere (the CSP blocks them).
  assert.equal(doc.querySelectorAll('style, [style]').length, 0);
  assert.ok(doc.body.classList.contains('dr-bench-open'));
  assert.equal(bench.querySelector('[aria-pressed="true"], .selected, :checked'), null);

  // A tap moves on at once, before the save returns.
  labelGate = gate();
  bench.querySelectorAll('.dr-bench-tile')[0].click();
  await tick(2);
  assert.ok(bench.textContent.includes('Usopp'), 'next scan shown while saving');
  const first = calls.filter(c => c[0] === '/api/v1/founder/scan-bench/label')[0][1];
  assert.equal(first.run_id, 'r1'); assert.equal(first.level, 'PRINTING');
  assert.equal(first.candidate_id, 'c1'); assert.equal(first.picked_from, 'CANDIDATES');
  assert.equal(first.queue_reason, 'UNLABELLED'); assert.equal(typeof first.seconds_on_screen, 'number');
  assert.equal(first.supersedes_label_id, undefined);
  labelGate.release(); labelGate = null; await tick(6);

  // Back replaces the last label with a new one (r1 again), never edits it.
  [...bench.querySelectorAll('.dr-bench-top button')].find(b => b.textContent === 'Back').click();
  await tick(2);
  assert.ok(bench.textContent.includes('Luffy'));
  [...bench.querySelectorAll('.dr-bench-bar button')].find(b => b.textContent === "Can't tell").click();
  await tick(6);
  // Two cards on screen: "printing unsure" asks which card, then a tap stores the card level.
  assert.ok(bench.textContent.includes('Usopp') && bench.textContent.includes('Nami'));
  const unsure = [...bench.querySelectorAll('.dr-bench-bar button')].find(b => b.textContent === 'Right card, printing unsure');
  unsure.click();
  assert.ok(!bench.querySelector('.dr-bench-picking-line').hidden && bench.classList.contains('dr-bench-picking'));
  [...bench.querySelectorAll('.dr-bench-tile')][1].click();
  await tick(6);
  const labels = () => calls.filter(c => c[0] === '/api/v1/founder/scan-bench/label').map(c => JSON.parse(JSON.stringify(c[1])));
  assert.deepEqual([labels()[1].run_id, labels()[1].level, labels()[1].supersedes_label_id], ['r1', 'CANT_TELL', 'L1']);
  assert.deepEqual([labels()[2].run_id, labels()[2].level, labels()[2].candidate_id], ['r1b', 'CARD', 'n1']);

  // r2 is back on screen (no candidates): the N key stores "not in catalogue"; a failed save is retried.
  assert.ok(bench.textContent.includes('No candidates for this scan'));
  failNextLabel = 1;
  doc.dispatchEvent(new w.KeyboardEvent('keydown', {key: 'n', bubbles: true}));
  await tick(12);
  const r2 = labels().filter(l => l.run_id === 'r2');
  assert.equal(r2.length, 2, 'retried after a failure');
  assert.equal(r2[1].level, 'NOT_IN_CATALOGUE');
  assert.equal(bench.querySelector('.dr-bench-top').textContent.includes('unsent'), false);

  // r3: a recheck says only that the earlier answer is hidden; "right card, can't tell printing" is card level.
  assert.ok(bench.textContent.includes('Recheck (earlier answer hidden)'));
  [...bench.querySelectorAll('.dr-bench-bar button')].find(b => b.textContent === 'Right card, printing unsure').click();
  await tick(6);
  const r3 = labels().filter(l => l.run_id === 'r3').pop();
  assert.deepEqual([r3.level, r3.candidate_id, r3.picked_from, r3.queue_reason], ['CARD', 'c9', 'CANDIDATES', 'RANK_BUG_8DEC']);
  assert.ok(bench.textContent.includes('Nothing left to label'));
  // An empty queue is asked once, not polled.
  const asked = calls.filter(c => c[0].startsWith('/api/v1/founder/scan-bench/queue?')).length;
  await tick(10);
  assert.equal(calls.filter(c => c[0].startsWith('/api/v1/founder/scan-bench/queue?')).length, asked);

  // Escape closes; reopening asks again and finds a new scan; Search finds a card that is not listed.
  doc.dispatchEvent(new w.KeyboardEvent('keydown', {key: 'Escape', bubbles: true}));
  assert.ok(bench.hidden);
  queue.push(item('r4', []));
  [...panel.querySelectorAll('button')].find(b => b.textContent === 'Open scan bench').click();
  await tick(8);
  assert.ok(!bench.hidden && bench.textContent.includes('No candidates for this scan'));
  doc.dispatchEvent(new w.KeyboardEvent('keydown', {key: 's', bubbles: true}));
  const sheet = bench.querySelector('.dr-bench-sheet');
  assert.ok(!sheet.hidden);
  const input = sheet.querySelector('input');
  input.value = 'OP01-024'; input.dispatchEvent(new w.Event('input', {bubbles: true}));
  await tick(120);
  assert.ok(calls.some(c => c[0] === '/api/v1/catalogue/search?q=OP01-024&limit=20'));
  [...sheet.querySelectorAll('li button')].find(b => b.textContent === 'This card').click();
  await tick(6);
  const r4 = labels().filter(l => l.run_id === 'r4').pop();
  assert.deepEqual([r4.level, r4.catalogue_id, r4.picked_from, r4.candidate_id], ['CARD', 'cat1', 'SEARCH', undefined]);
  assert.ok(sheet.hidden, 'the search closes on the next scan');
  // Signing out empties the bench.
  w.dispatchEvent(new w.Event('hub-session-cleared'));
  assert.ok(panel.hidden && bench.hidden);
  console.log('founder-scan-bench: ok');
})().catch(error => { console.error(error); process.exit(1); });
