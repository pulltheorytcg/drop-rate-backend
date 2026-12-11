// Scan bench count (9 Dec 2026): "N left" falls only when a scan is labelled or skipped, never because the next
// scans were fetched ahead. The fake server counts like the real one: every scan the page passes as "skip"
// (labelled, skipped or merely held ahead) is left out of "remaining", and labelled scans leave the queue.
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const source = fs.readFileSync(path.join(__dirname, '../../backend/app/static/founder-scan-bench.js'), 'utf8');
const tick = async (n = 6) => { for (let i = 0; i < n; i++) await new Promise(resolve => setTimeout(resolve, 3)); };

(async () => {
  const dom = new JSDOM(`<head></head><body><div id="business-content"><section class="founder-control-groups"></section></div></body>`,
    {url: 'https://example.test/owner#founders', runScripts: 'outside-only', pretendToBeVisual: true});
  const w = dom.window;
  w.eval(`var state = {session: {access_token: "t"}}; var apiRequest = async (url, options = {}) => window.__api(url, options);`);
  w.URL.createObjectURL = () => 'blob:x'; w.URL.revokeObjectURL = () => {};
  w.fetch = async () => ({ok: true, blob: async () => new w.Blob(['x'])});
  const scans = Array.from({length: 10}, (_, i) => ({run_id: `r${i}`, reason: i < 7 ? 'UNLABELLED' : 'SELLER_RECHECK'}));
  const labelled = new Set();
  let queueCalls = 0, queueGate = null;
  w.__api = async (url, options) => {
    if (url.startsWith('/api/v1/founder/scan-bench/queue?')) {
      queueCalls += 1;
      if (queueGate) await queueGate;   // the server answers the queue only after a label sent later is saved
      const skip = new Set(decodeURIComponent(url.split('skip=')[1] || '').split(',').filter(Boolean));
      const open = scans.filter(s => !labelled.has(s.run_id) && !skip.has(s.run_id));
      const groups = {};
      for (const s of open) groups[s.reason] = (groups[s.reason] || 0) + 1;
      return {items: open.slice(0, 3).map(s => ({run_id: s.run_id, queue_reason: s.reason,
        photo_url: `/api/v1/founder/scan-bench/photo/${s.run_id}`, cards: []})),
        remaining: open.length, remaining_by_group: groups, done: labelled.size, labelled: {}, disputed: 0};
    }
    if (url === '/api/v1/founder/scan-bench/label') {
      const body = JSON.parse(options.body); labelled.add(body.run_id);
      return {label_id: `L-${body.run_id}`};
    }
    if (url === '/api/v1/founder/scan-bench/withdraw') {
      const body = JSON.parse(options.body); labelled.delete(body.run_id);
      return {label_id: `W-${body.run_id}`};
    }
    throw new Error(`unexpected ${url}`);
  };
  w.eval(source);
  const doc = w.document;
  doc.dispatchEvent(new w.CustomEvent('hub:founder-access', {detail: {allowed: true}}));
  const panel = doc.querySelector('[aria-label="Scan bench labelling"]');
  const bench = doc.querySelector('.dr-bench[aria-label="Scan bench"]');
  const progress = () => bench.querySelector('.dr-bench-progress').textContent;
  const groups = () => bench.querySelector('.dr-bench-groups').textContent;
  const bar = text => [...bench.querySelectorAll('.dr-bench-bar button')].find(b => b.textContent === text);
  const top = name => bench.querySelector(`.dr-bench-top [aria-label="${name}"]`);
  // done and left from the progress bar (value done, max total); the header says what is left in words
  const counts = () => {
    const meter = bench.querySelector('progress.dr-bench-meter');
    return {done: meter.value, left: meter.max - meter.value, text: progress()};
  };

  [...panel.querySelectorAll('button')].find(b => b.textContent === 'Open scan bench').click();
  await tick(12);
  assert.ok(queueCalls >= 2, 'the page fetched ahead');
  assert.deepEqual(counts(), {done: 0, left: 10, text: '3 to settle · 7 new'}, 'fetching ahead does not lower the count');
  assert.equal(groups(), 'Left: 7 never labelled · 3 seller rechecks. Never-labelled scans come first.');

  bar("Can't tell from this photo").click();   // a label
  assert.deepEqual(counts(), {done: 1, left: 9, text: '3 to settle · 6 new'}, 'the count moves at once, before any new request returns');
  await tick(12);
  assert.deepEqual(counts(), {done: 1, left: 9, text: '3 to settle · 6 new'}, 'a label moves the count by one');
  assert.match(groups(), /^Left: 6 never labelled · 3 seller rechecks/);

  top('Skip').click();                // a skip
  assert.deepEqual(counts(), {done: 1, left: 8, text: '3 to settle · 5 new'}, 'a skip lowers "left" at once');
  await tick(12);
  assert.deepEqual(counts(), {done: 1, left: 8, text: '3 to settle · 5 new'});

  await tick(20);                     // more fetching ahead, no taps
  assert.deepEqual(counts(), {done: 1, left: 8, text: '3 to settle · 5 new'}, 'still no change without a tap');

  top('Back').click();                // back to the labelled scan: its label is withdrawn, so it is unlabelled again
  assert.deepEqual(counts(), {done: 0, left: 9, text: '3 to settle · 6 new'}, 'going back takes the label off the count at once');
  await tick(12);
  assert.deepEqual(counts(), {done: 0, left: 9, text: '3 to settle · 6 new'}, 'and the server agrees once the withdrawal is saved');
  bar("Can't tell from this photo").click();   // labelled again
  assert.deepEqual(counts(), {done: 1, left: 8, text: '3 to settle · 5 new'});
  await tick(12);
  assert.deepEqual(counts(), {done: 1, left: 8, text: '3 to settle · 5 new'}, 'labelling again counts once');
  await tick(20);                     // later fetches (after the withdrawal and the new label) agree
  assert.deepEqual(counts(), {done: 1, left: 8, text: '3 to settle · 5 new'});
  // The race seen on a phone: the queue request leaves before a label, and the server saves the label first.
  // The label must still count once ("3 of 9", never "4 of 10").
  let release; queueGate = new Promise(resolve => { release = resolve; });
  const asked = queueCalls;
  bar("Can't tell from this photo").click();
  await tick(12);
  assert.ok(queueCalls > asked, 'a queue request is on its way');
  assert.deepEqual(counts(), {done: 2, left: 7, text: '3 to settle · 4 new'});
  queueGate = null; release();
  await tick(20);
  assert.deepEqual(counts(), {done: 2, left: 7, text: '3 to settle · 4 new'}, 'a label saved during a queue request counts once');
  console.log('founder-scan-bench-count: ok');
})().catch(error => { console.error(error); process.exit(1); });
