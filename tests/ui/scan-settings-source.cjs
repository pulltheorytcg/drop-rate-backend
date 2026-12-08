/* 8 Dec 2026: GET /api/v1/recognition/status answered 422 for 19 hours (#1495) and the scanner silently ran on its
   defaults. Now: a failed /status is recorded in the scanner's events, every scan's timing says whether it ran with
   the server's settings or the defaults, and founders see a marker. Sellers see nothing new. */
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const base = path.join(__dirname, '../../backend/app/static');
const source = fs.readFileSync(path.join(base, 'scanner-flow.js'), 'utf8');
const priceSource = fs.readFileSync(path.join(base, 'reference-value-display.js'), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));
async function settle() { for (let i = 0; i < 20; i++) await tick(); await new Promise(resolve => setTimeout(resolve, 40)); }
let checks = 0;

const answer = {run: {id: 'run-1', decision: 'EXACT_CANDIDATE', top_catalogue_id: 'card-1',
  ai_observation: {object_type: 'CARD', game: 'One Piece', language: 'English'}},
  candidates: [{id: 'candidate-1', catalogue_id: 'card-1', rank: 1, score: 0.9, source_kind: 'CATALOGUE',
    candidate_snapshot: {name: 'Nami', game: 'One Piece', set_name: 'Set 1', card_number: 'OP01-016', language: 'English', product_type: 'CARD'}}]};

function fixture({settings, founder}) {
  const dom = new JSDOM('<button id="launch">Scan</button>', {url: 'https://example.test', runScripts: 'outside-only', pretendToBeVisual: true});
  const w = dom.window;
  w.HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  w.HTMLDialogElement.prototype.close = function () { this.open = false; };
  w.HTMLMediaElement.prototype.play = async () => {};
  w.URL.createObjectURL = () => 'blob:preview'; w.URL.revokeObjectURL = () => {};
  w.fetch = async () => ({ok: false});
  w.eval(priceSource); w.eval(source);
  const calls = [];
  const options = {role: 'seller',
    session: () => ({access_token: 'test-token', user: {id: 'account-a'}}),
    scanSettings: settings,
    request: async (url, opts = {}) => {
      calls.push({url, body: opts.body ? JSON.parse(opts.body) : null});
      if (url === '/api/v1/recognition/resolve') return answer;
      return {};
    },
    afterSave: async () => {}, viewInventory: () => {}};
  if (founder !== undefined) options.founder = () => founder;
  const scanner = new w.DropRateScanner.Scanner(options);
  return {w, scanner, calls, finish: () => { scanner.destroy(); w.close(); }};
}
const failing = status => async () => { const error = new Error('Unprocessable'); error.status = status; throw error; };
const strip = f => f.scanner.find('.dr-scan-strip').textContent;

(async () => {
  // /status fails (the 422 of 8 Dec), founder: the event, the marker, and "defaults" on the scan's timing.
  {
    const f = fixture({settings: failing(422), founder: true});
    await settle();
    assert.equal(f.scanner.settingsSource, 'defaults'); assert.equal(f.scanner.settingsStatus, 422);
    const events = f.calls.filter(c => c.url === '/api/v1/scanner/events').flatMap(c => c.body.events);
    assert.ok(events.some(e => e.event === 'SETTINGS_FAILED' && e.reason === 'http_4xx'), 'the failure is in the scanner events');
    assert.match(strip(f), /scan settings did not load \(error 422\)/);
    await f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    const timing = f.calls.find(c => c.url.endsWith('/client-timing'));
    assert.equal(timing.body.settings, 'defaults'); assert.equal(timing.body.settings_status, 422);
    f.finish(); checks++;
  }
  // The same failure for a seller: recorded the same way, no marker.
  for (const founder of [false, undefined]) {
    const f = fixture({settings: failing(500), founder});
    await settle();
    const events = f.calls.filter(c => c.url === '/api/v1/scanner/events').flatMap(c => c.body.events);
    assert.ok(events.some(e => e.event === 'SETTINGS_FAILED' && e.reason === 'http_5xx'));
    assert.doesNotMatch(strip(f), /scan settings/);
    await f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    assert.equal(f.calls.find(c => c.url.endsWith('/client-timing')).body.settings, 'defaults');
    f.finish(); checks++;
  }
  // No answer at all (network): reason "network", status 0 not sent.
  {
    const f = fixture({settings: async () => { throw new TypeError('Failed to fetch'); }, founder: true});
    await settle();
    const events = f.calls.filter(c => c.url === '/api/v1/scanner/events').flatMap(c => c.body.events);
    assert.ok(events.some(e => e.event === 'SETTINGS_FAILED' && e.reason === 'network'));
    assert.match(strip(f), /scan settings did not load \(no answer\)/);
    await f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    const body = f.calls.find(c => c.url.endsWith('/client-timing')).body;
    assert.equal(body.settings, 'defaults'); assert.equal(body.settings_status, undefined);
    f.finish(); checks++;
  }
  // /status answers: "server", no event, no marker.
  {
    const f = fixture({settings: async () => ({scan_settings: {max_concurrent_scans: 3}}), founder: true});
    await settle();
    assert.equal(f.scanner.settingsSource, 'server'); assert.equal(f.scanner.scanLimit, 3);
    assert.doesNotMatch(strip(f), /scan settings/);
    await f.scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
    assert.equal(f.calls.find(c => c.url.endsWith('/client-timing')).body.settings, 'server');
    const events = f.calls.filter(c => c.url === '/api/v1/scanner/events').flatMap(c => c.body.events);
    assert.ok(!events.some(e => e.event === 'SETTINGS_FAILED'));
    f.finish(); checks++;
  }
  console.log(`Scan settings source: ${checks} failed-founder, failed-seller, no-answer and loaded scenarios passed.`);
})().catch(error => { console.error(error); process.exit(1); });
