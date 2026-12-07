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
    return {mode: 'READ_ONLY', today: day(), last_7_days: day({scans: 598, free_errors: 1, free_right_rate: null})};
  };
  w.eval(source);
  assert.equal(w.document.querySelector('[aria-label="Free reader health"]'), null, 'nothing before founder access');
  w.document.dispatchEvent(new w.CustomEvent('hub:founder-access', {detail: {allowed: true}}));
  const panel = w.document.querySelector('[aria-label="Free reader health"]');
  assert.ok(panel && !panel.hidden);
  assert.equal(calls.length, 0, 'loads only on request');
  panel.querySelector('button').click(); await tick(); await tick();
  assert.deepEqual(calls, [{url: '/api/v1/founder/recognition/free-reader-health', method: 'GET'}]);
  const items = [...panel.querySelectorAll('li')].map(li => li.textContent);
  assert.equal(items.length, 2);
  assert.match(items[0], /^Today: 40 scans; free reader ran on 10, would have answered 3 \(by tap: 2 right, 0 wrong, 1 not judged \(100% right\)\); paid reader called 38, 36 without a free answer; all taps 4 right, 1 wrong\. Silent most often: unreadable 4, no strip text 2, <b>x<\/b> 1\.$/);
  assert.match(items[1], /^Last 7 days: 598 scans;.*not judged\);.*Reader errors: 1\.$/);
  assert.equal(panel.querySelector('li b'), null, 'text, never HTML');
  assert.equal(panel.querySelector('[role="status"]').textContent, 'Shadow only: live answers are not recorded yet.');
  w.document.dispatchEvent(new w.CustomEvent('hub:founder-access', {detail: {allowed: false}}));
  assert.equal(panel.hidden, true); assert.equal(panel.querySelectorAll('li').length, 0);
  assert.doesNotMatch(source, /innerHTML/);
  dom.window.close();
  console.log('PASS founder free reader health: founder only, on request, both windows, text only');
})().catch(error => { console.error(error); process.exit(1); });
