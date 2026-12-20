// Founders page: "Scanner picture indexes" (20 Dec 2026). Hidden until founder access; nothing loads until Check;
// Build is offered only after a check that shows the switch on, the reader reachable, nothing building and a game
// not ready; a build posts once and then re-reads; text, never HTML; cleared when signed out.
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const source = fs.readFileSync(path.join(__dirname, '../../backend/app/static/founder-reader-indexes.js'), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));
const settle = async () => { for (let i = 0; i < 6; i += 1) await tick(); };
const PATH = '/api/v1/founder/recognition/reader-indexes';
const game = (state, extra = {}) => ({library_pictures: 10115, state, urls: null, rows: null, missing: null, ...extra});
const missing = {enabled: true, reader: 'OK', all_ready: false, ready: [],
                 games: {ONE_PIECE_CARD_GAME: game('MISSING'), '<b>POKEMON_TCG</b>': game('MISSING', {library_pictures: 36325})}};
const building = {...missing, games: {ONE_PIECE_CARD_GAME: game('BUILDING'), POKEMON_TCG: game('QUEUED')}};
const ready = {...missing, all_ready: true,
               games: {ONE_PIECE_CARD_GAME: game('READY', {rows: 10100, missing: 15, restored: true})}};

(async () => {
  const dom = new JSDOM(`<div id="business-content"><section class="founder-control-groups"></section></div>`,
    {url: 'https://example.test/owner#founders', runScripts: 'outside-only'});
  const w = dom.window, calls = [];
  w.eval(`var apiRequest = async (url, options = {}) => window.__api(url, options);`);
  w.__api = async (url, options) => {
    const method = options.method || 'GET';
    calls.push(`${method} ${url}`);
    if (method === 'POST') { if (w.__postError) throw new w.Error(w.__postError); return {sent: {}}; }
    return w.__next;
  };
  w.eval(source);
  assert.equal(w.document.querySelector('[aria-label="Scanner picture indexes"]'), null, 'nothing before founder access');
  w.document.dispatchEvent(new w.CustomEvent('hub:founder-access', {detail: {allowed: true}}));
  const panel = w.document.querySelector('[aria-label="Scanner picture indexes"]');
  const [check, build] = panel.querySelectorAll('button');
  const status = () => panel.querySelector('[role="status"]').textContent;
  const items = () => [...panel.querySelectorAll('li')].map(li => li.textContent);
  assert.ok(!panel.hidden);
  assert.equal(calls.length, 0, 'loads only on request');
  assert.equal(build.disabled, true, 'no build before a check');
  build.click(); await settle();
  assert.equal(calls.length, 0, 'a disabled build sends nothing');

  // Check: not built, switch on -> build offered.
  w.__next = missing;
  check.click(); await settle();
  assert.deepEqual(calls, [`GET ${PATH}`]);
  assert.deepEqual(items(), ['ONE PIECE CARD GAME: not built, 10,115 library pictures',
                             '<b>POKEMON TCG</b>: not built, 36,325 library pictures']);
  assert.equal(panel.querySelector('li b'), null, 'text, never HTML');
  assert.equal(status(), 'Not every game is ready. Build picture indexes to start.');
  assert.equal(build.disabled, false);

  // Build: one POST, then a re-read; building -> no second build offered.
  w.__next = building;
  build.click(); build.click(); await settle();
  assert.deepEqual(calls.slice(1), [`POST ${PATH}`, `GET ${PATH}`], 'a double tap posts once');
  assert.equal(status(), 'Building. Check again in a few minutes.');
  assert.equal(build.disabled, true);
  assert.equal(check.disabled, false);

  // Ready: nothing to build.
  w.__next = ready;
  check.click(); await settle();
  assert.deepEqual(items(), ['ONE PIECE CARD GAME: ready, 10,115 library pictures, 10,100 in the index, 15 could not be fetched, restored after a restart']);
  assert.equal(status(), "Every game's index is ready.");
  assert.equal(build.disabled, true);

  // Switch off, reader down: no build either way.
  w.__next = {...missing, enabled: false};
  check.click(); await settle();
  assert.equal(status(), 'Building is switched off (TCG_R7C_READER_INDEXES).');
  assert.equal(build.disabled, true);
  w.__next = {...missing, reader: 'NOT_CONFIGURED', games: {ONE_PIECE_CARD_GAME: game('MISSING')}};
  check.click(); await settle();
  assert.equal(status(), 'The reader did not answer (not configured).');
  assert.equal(build.disabled, true);

  // The build refused (for example one already running): said plainly, no re-read, build stays off until a check.
  w.__next = missing;
  check.click(); await settle();
  w.__postError = 'A build is already running';
  const before = calls.length;
  build.click(); await settle();
  assert.deepEqual(calls.slice(before), [`POST ${PATH}`]);
  assert.equal(status(), 'Could not start the build: A build is already running');
  assert.equal(build.disabled, true);
  assert.equal(check.disabled, false);

  // Signed out: cleared and hidden.
  w.dispatchEvent(new w.Event('hub-session-cleared'));
  assert.equal(panel.hidden, true);
  assert.equal(panel.querySelectorAll('li').length, 0);
  assert.equal(build.disabled, true);
  console.log('founder-reader-indexes: ok');
})().catch(error => { console.error(error); process.exit(1); });
