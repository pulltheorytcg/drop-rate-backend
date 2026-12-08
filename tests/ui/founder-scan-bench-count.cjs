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
  let queueCalls = 0;
  w.__api = async (url, options) => {
    if (url.startsWith('/api/v1/founder/scan-bench/queue?')) {
      queueCalls += 1;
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
    throw new Error(`unexpected ${url}`);
  };
  w.eval(source);
  const doc = w.document;
  doc.dispatchEvent(new w.CustomEvent('hub:founder-access', {detail: {allowed: true}}));
  const panel = doc.querySelector('[aria-label="Scan bench labelling"]');
  const bench = doc.querySelector('.dr-bench[aria-label="Scan bench"]');
  const progress = () => bench.querySelector('.dr-bench-progress').textContent;
  const groups = () => bench.querySelector('.dr-bench-groups').textContent;
  const bar = text => [...bench.querySelectorAll('button')].find(b => b.textContent === text);

  [...panel.querySelectorAll('button')].find(b => b.textContent === 'Open scan bench').click();
  await tick(12);
  assert.ok(queueCalls >= 2, 'the page fetched ahead');
  assert.equal(progress(), '0 done · 10 left', 'fetching ahead does not lower the count');
  assert.equal(groups(), 'Left: 7 never labelled · 3 seller rechecks. Never-labelled scans come first.');

  bar("Can't tell").click();          // a label
  assert.equal(progress(), '1 done · 9 left', 'the count falls at once, before any new request returns');
  await tick(12);
  assert.equal(progress(), '1 done · 9 left', 'a label lowers the count by one');
  assert.match(groups(), /^Left: 6 never labelled · 3 seller rechecks/);

  bar('Skip').click();                // a skip
  assert.equal(progress(), '1 done · 8 left', 'a skip lowers the count at once');
  await tick(12);
  assert.equal(progress(), '1 done · 8 left', 'a skip lowers the count by one');

  await tick(20);                     // more fetching ahead, no taps
  assert.equal(progress(), '1 done · 8 left', 'still no change without a tap');

  bar('Back').click();                // back to the labelled scan: replacing it is not a new scan
  await tick(4);
  assert.equal(progress(), '1 done · 8 left', 'going back does not change the count');
  bar('Not in our catalogue').click();   // the replacement label
  await tick(12);
  assert.equal(progress(), '1 done · 8 left', 'a replacement label is not counted twice');
  console.log('founder-scan-bench-count: ok');
})().catch(error => { console.error(error); process.exit(1); });
