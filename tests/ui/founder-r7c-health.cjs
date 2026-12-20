// Founders page: "R7c shadow health" (12 Dec 2026, R7c live part 4). Hidden until founder access; Show loads the
// read-only report: the gate line, agreed / answered with the interval by branch and game vote, silences and every
// wrong, as text, never HTML.
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const source = fs.readFileSync(path.join(__dirname, '../../backend/app/static/founder-r7c-health.js'), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));
const tally = (agreed, answered, low, high) => ({answered, agreed, wrong: answered - agreed, wilson95: [low, high]});
const report = {
  mode: 'READ_ONLY', since: '2026-12-12', scope: 'ALL_ACCOUNTS', shadowed: 60, shadow_errors: 1, confirmed: 41,
  overall: tally(37, 38, 0.8655, 0.9953),
  by_branch: {today: tally(30, 30, 0.8866, 1), r7c: tally(7, 8, 0.5291, 0.9776)},
  r7c_by_game_vote: {number: tally(6, 6, 0.6097, 1), picture: tally(1, 2, 0.0945, 0.9055)},
  silent: {GAME_UNCERTAIN: 2, R7C_SILENT: 1},
  wrongs: [{run: 'abcd1234', at: '2026-12-13T10:00:00+00:00', branch: 'r7c', game_by: 'picture',
            shadow: {number: 'OP06-012', name: '<b>Nami</b>'}, confirmed: {number: 'OP06-007', name: 'Kyros'}}],
  gate: {lower_bound_at_least: 0.98, meets: false, answered_needed_with_wrongs_so_far: 279,
         answered_needed: {0: 188, 1: 279, 2: 360}},
};

(async () => {
  const dom = new JSDOM(`<div id="business-content"><section class="founder-control-groups"></section></div>`,
    {url: 'https://example.test/owner#founders', runScripts: 'outside-only'});
  const w = dom.window, calls = [];
  w.eval(`var apiRequest = async (url, options = {}) => window.__api(url, options);`);
  w.__api = async (url, options) => { calls.push(url); return w.__next; };
  w.__next = report;
  w.eval(source);
  assert.equal(w.document.querySelector('[aria-label="R7c shadow health"]'), null, 'nothing before founder access');
  w.document.dispatchEvent(new w.CustomEvent('hub:founder-access', {detail: {allowed: true}}));
  const panel = w.document.querySelector('[aria-label="R7c shadow health"]');
  assert.ok(panel && !panel.hidden);
  assert.equal(calls.length, 0, 'loads only on request');
  panel.querySelector('button').click(); await tick(); await tick();
  assert.deepEqual(calls, ['/api/v1/founder/recognition/r7c-shadow-health']);
  assert.equal(panel.querySelector('.founder-r7c-gate').textContent,
    'Gate not met yet: lower bound 86.6%, needs 98.0%. With 1 wrong that takes 279 answered (0 wrong: 188, 1: 279, 2: 360).');
  const items = [...panel.querySelectorAll('.founder-r7c-lines li')].map(li => li.textContent);
  assert.deepEqual(items, [
    '60 scans shadowed, 41 with a confirmed card, 1 shadow errors.',
    'All answers: 37 of 38 agreed, 1 wrong (95%: 86.6%–99.5%)',
    "Today's free reader first: 30 of 30 agreed, 0 wrong (95%: 88.7%–100.0%)",
    'R7c fill-in: 7 of 8 agreed, 1 wrong (95%: 52.9%–97.8%)',
    'R7c, game by number: 6 of 6 agreed, 0 wrong (95%: 61.0%–100.0%)',
    'R7c, game by picture: 1 of 2 agreed, 1 wrong (95%: 9.4%–90.5%)',
    'Silent on confirmed scans: game uncertain 2, r7c silent 1.']);
  const wrong = [...panel.querySelectorAll('.founder-r7c-wrongs li')].map(li => li.textContent);
  assert.deepEqual(wrong, ['2026-12-13 abcd1234 (R7c, game by picture): said OP06-012 <b>Nami</b>, confirmed OP06-007 Kyros.']);
  assert.equal(panel.querySelector('.founder-r7c-wrongs b'), null, 'text, never HTML');
  assert.equal(panel.querySelector('[role="status"]').textContent, 'Since 2026-12-12. Every shadowed account. Read only.');
  // Every account shadowed: founder and test accounts beside other sellers, only once a seller scan is answered.
  w.__next = {...report, by_account: {listed: tally(30, 30, 0.8866, 1), seller: tally(7, 8, 0.5291, 0.9776)}};
  panel.querySelector('button').click(); await tick(); await tick();
  const split = [...panel.querySelectorAll('.founder-r7c-lines li')].map(li => li.textContent);
  assert.deepEqual(split.slice(4, 6), ['Founder and test accounts: 30 of 30 agreed, 0 wrong (95%: 88.7%–100.0%)',
                                       'Other seller accounts: 7 of 8 agreed, 1 wrong (95%: 52.9%–97.8%)']);
  w.__next = {...report, by_account: {listed: tally(37, 38, 0.8655, 0.9953), seller: tally(0, 0, 0, 0)}};
  panel.querySelector('button').click(); await tick(); await tick();
  assert.equal([...panel.querySelectorAll('.founder-r7c-lines li')].length, items.length, 'no split without seller scans');
  // The gate met, before the migration: the scope is named.
  w.__next = {...report, scope: 'FOUNDER_ACCOUNTS_ONLY', wrongs: [], overall: tally(200, 200, 0.9812, 1),
              gate: {...report.gate, meets: true}};
  panel.querySelector('button').click(); await tick(); await tick();
  assert.equal(panel.querySelector('.founder-r7c-gate').textContent, 'Gate met: the lower bound 98.1% is at least 98.0%.');
  assert.match(panel.querySelector('[role="status"]').textContent, /own accounts only until the health migration/);
  assert.equal(panel.querySelector('h3').hidden, true, 'no wrongs heading without wrongs');
  // Signed out: cleared and hidden.
  w.dispatchEvent(new w.Event('hub-session-cleared'));
  assert.equal(panel.hidden, true);
  assert.equal(panel.querySelectorAll('li').length, 0);
  console.log('founder-r7c-health: ok');
})().catch(error => { console.error(error); process.exit(1); });
