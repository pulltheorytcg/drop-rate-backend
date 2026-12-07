// Founders page: "Free reader health" (7 Dec 2026). Hidden until founder access; Show loads the read-only
// report and lists today and the last 7 days as text, never HTML.
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const source = fs.readFileSync(path.join(__dirname, '../../backend/app/static/founder-free-reader.js'), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));
const day = (over = {}) => ({scans: 40, shadow_ran: 10, free_answered: 3, free_silent: 7, free_errors: 0,
  free_agrees_with_paid: 3, free_right_by_tap: 2, free_wrong_by_tap: 0, free_not_judged: 1, free_right_rate: 1,
  tapped: 5, tapped_right: 4, tapped_wrong: 1, paid_called: 38, paid_fallback: 36, live_answered: null,
  live_note: 'Shadow only: live answers are not recorded yet.', silence_causes: {UNREADABLE: 4, '<b>X</b>': 1, NO_STRIP_TEXT: 2}, ...over});

(async () => {
  const dom = new JSDOM(`<div id="business-content"><section class="founder-control-groups"></section></div>`,
    {url: 'https://example.test/owner#founders', runScripts: 'outside-only'});
  const w = dom.window, calls = [];
  w.eval(`var apiRequest = async (url, options = {}) => window.__api(url, options);`);
  w.__api = async (url, options) => {
    calls.push({url, method: options.method || 'GET'});
    if (url.endsWith('/free-reader-speed-check')) {
      if (options.method === 'POST') return {started: true};
      return {running: false, last: {started_at: '2026-12-07T13:00:00Z', passes: false, free_read_p95_ms: 6450,
        ocr_p95_ms: 1800, paid_read_p50_ms: 17200, frame_p95_ms: 640, locks_formed: 21,
        limits: {free_read_p95_ms: 6000, frame_p95_ms: 1000},
        breakdown: {ocr: {p95: 1800}, picture_downloads: {p95: 2400}, picture_model: {p95: 900}, orb: {p95: 300}, rest: {p95: 150}},
        scan_errors: 1, frame_errors: 2, scan_busy: 0, frame_busy: 3, right_first_paced: 14, scans: 30,
        reader: {available: true, rss_peak_mb: 1500.5, cpu_avg_vcpu: 2.1}, why: ['free-read p95 6450 ms is over 6000 ms', '<b>x</b>']}};
    }
    return {mode: 'READ_ONLY', today: day(), last_7_days: day({scans: 598, free_errors: 1, free_right_rate: null})};
  };
  w.eval(source);
  assert.equal(w.document.querySelector('[aria-label="Free reader health"]'), null, 'nothing before founder access');
  w.document.dispatchEvent(new w.CustomEvent('hub:founder-access', {detail: {allowed: true}}));
  const panel = w.document.querySelector('[aria-label="Free reader health"]');
  assert.ok(panel && !panel.hidden);
  assert.equal(calls.length, 0, 'loads only on request');
  panel.querySelector('button').click(); await tick(); await tick();
  await tick(); await tick();
  assert.deepEqual(calls, [{url: '/api/v1/founder/recognition/free-reader-health', method: 'GET'},
    {url: '/api/v1/founder/recognition/free-reader-speed-check', method: 'GET'}]);
  // 7 Dec 2026: the last live-speed check, as text.
  assert.equal(panel.querySelector('.founder-free-reader-speed').textContent,
    'Live-speed check, 07/12/2026, 13:00:00: FAIL. Free read p95 6.5 s (limit 6.0 s; reading only 1.8 s; paid read median 17.2 s), ' +
    'pre-read frames p95 0.6 s (limit 1.0 s), 3 reader errors, 3 refused as busy, right first 14 of 30, number lock on 21 of 30. Where the time goes (p95): reading 1.8 s, picture downloads 2.4 s, picture model 0.9 s, ORB 0.3 s, the rest 0.1 s. ' +
    'Reader peak 1500.5 MB, 2.1 vCPU average. Why: free-read p95 6450 ms is over 6000 ms; <b>x</b>.');
  assert.equal(panel.querySelector('.founder-free-reader-speed b'), null, 'text, never HTML');
  [...panel.querySelectorAll('button')].find(b => b.textContent === 'Run live-speed check').click(); await tick(); await tick();
  assert.deepEqual(calls.at(-1), {url: '/api/v1/founder/recognition/free-reader-speed-check', method: 'POST'});
  assert.match(panel.querySelector('.founder-free-reader-speed').textContent, /^Live-speed check started/);
  const items = [...panel.querySelectorAll('li')].map(li => li.textContent);
  assert.equal(items.length, 2);
  assert.match(items[0], /^Today: 40 scans; free reader ran on 10, would have answered 3 \(by tap: 2 right, 0 wrong, 1 not judged \(100% right\)\); paid reader called 38, 36 without a free answer; all taps 4 right, 1 wrong\. Silent most often: unreadable 4, no strip text 2, <b>x<\/b> 1\.$/);
  assert.match(items[1], /^Last 7 days: 598 scans;.*not judged\);.*Reader errors: 1\.$/);
  assert.equal(panel.querySelector('li b'), null, 'text, never HTML');
  assert.equal(panel.querySelectorAll('[role="status"]')[0].textContent, 'Shadow only: live answers are not recorded yet.');
  // 7 Dec 2026: download one measurement export by key with the page's own session; the zip is saved.
  {
    const fetched = [], saved = [];
    w.eval(`var state = {session: {access_token: 'token-1'}};`);
    w.fetch = async (url, options) => { fetched.push({url, auth: options.headers.Authorization});
      return {ok: true, status: 200, blob: async () => new w.Blob(['zip'])}; };
    w.URL.createObjectURL = () => 'blob:1'; w.URL.revokeObjectURL = () => {};
    w.HTMLAnchorElement.prototype.click = function () { saved.push(this.download); };
    const input = panel.querySelector('input[aria-label="Export key"]');
    const button = [...panel.querySelectorAll('button')].find(b => b.textContent === 'Download export');
    const statusLine = panel.querySelector('.founder-export-status');
    input.value = 'drop-rate/private-media/' + 'a'.repeat(64) + '.webp'; button.click(); await tick();
    assert.equal(fetched.length, 0); assert.equal(statusLine.textContent, 'That is not an export key.');
    input.value = ' drop-rate/exports/' + 'ab'.repeat(32) + '.zip '; button.click(); await tick(); await tick(); await tick();
    assert.deepEqual(fetched, [{url: '/api/v1/founder/exports/drop-rate/exports/' + 'ab'.repeat(32) + '.zip', auth: 'Bearer token-1'}]);
    assert.deepEqual(saved, ['export-' + 'ab'.repeat(6) + '.zip']); assert.equal(statusLine.textContent, 'Saved.');
    w.fetch = async () => ({ok: false, status: 404});
    button.click(); await tick(); await tick();
    assert.equal(statusLine.textContent, 'Could not download: not found');
  }
  w.document.dispatchEvent(new w.CustomEvent('hub:founder-access', {detail: {allowed: false}}));
  assert.equal(panel.hidden, true); assert.equal(panel.querySelectorAll('li').length, 0);
  assert.doesNotMatch(source, /innerHTML/);
  dom.window.close();
  console.log('PASS founder free reader health: founder only, on request, both windows, text only');
})().catch(error => { console.error(error); process.exit(1); });
