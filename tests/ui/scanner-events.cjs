/* Video review 4 Dec 2026, item F: a refused AI call is "busy", not "No match
   found"; camera and thumbnail events are kept per session (no images, no ids
   beyond a random session key). The real scanner runs in jsdom. */
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const base = path.join(__dirname, '../../backend/app/static');
const source = fs.readFileSync(path.join(base, 'scanner-flow.js'), 'utf8');
const priceSource = fs.readFileSync(path.join(base, 'reference-value-display.js'), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));
const settle = async () => { for (let i = 0; i < 12; i += 1) await tick(); };
let checks = 0;

function fixture(resolve) {
  const dom = new JSDOM('<button id="launch">Scan</button>', {url: 'https://example.test', runScripts: 'outside-only', pretendToBeVisual: true});
  const w = dom.window;
  w.HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  w.HTMLDialogElement.prototype.close = function () { this.open = false; };
  w.HTMLMediaElement.prototype.play = async () => {};
  w.URL.createObjectURL = () => 'blob:preview'; w.URL.revokeObjectURL = () => {};
  w.fetch = async () => ({ok: false});
  w.eval(priceSource); w.eval(source);
  const calls = [];
  const scanner = new w.DropRateScanner.Scanner({role: 'seller',
    session: () => ({access_token: 'test-token', user: {id: 'account-a'}}),
    request: async (url, options = {}) => { calls.push({url, ...options}); return url.endsWith('/resolve') ? resolve : {}; },
    afterSave: async () => {}, viewInventory: () => {}});
  scanner.startCamera = async () => {};
  return {w, scanner, calls};
}
const failed = detail => ({run: {id: 'run-f', status: 'FAILED', decision: 'FAILED', error_code: 'VISION_PROVIDER_ERROR',
  error_detail: detail, top_catalogue_id: null}, candidates: []});

(async () => {
  // The AI service refused: busy, photo kept, never "No match found".
  for (const [detail, expected] of [
    ['Recognition vision rate limit reached', /Scanning is busy right now\. Your photo is kept/],
    ['Scanning is busy right now. Your photo is saved; try again in a moment.', /^Scanning is busy right now\. Your photo is saved/]]) {
    const f = fixture(failed(detail));
    await f.scanner.recognise('data:image/jpeg;base64,AA==');
    const item = f.scanner.items[0];
    assert.equal(item.guess, 'Scanning busy · photo kept');
    assert.match(item.error, expected);
    assert.ok(item.photo, 'the photo is kept for retry');
    f.scanner.destroy(); f.w.close(); checks++;
  }
  // Any other failure keeps its own wording.
  {
    const f = fixture({...failed('Image could not be decoded'), run: {...failed('').run, error_code: 'IMAGE_INVALID', error_detail: 'Image could not be decoded'}});
    await f.scanner.recognise('data:image/jpeg;base64,AA==');
    assert.notEqual(f.scanner.items[0].guess, 'Scanning busy · photo kept');
    f.scanner.destroy(); f.w.close(); checks++;
  }
  // Events: a fixed list, one random session key, sent when the scanner closes.
  {
    const f = fixture(failed('x'));
    f.scanner.stream = {getTracks: () => []}; f.scanner.view = 'camera';
    f.scanner.recordEvent('CAMERA_STARTED');
    f.scanner.telemetry.stallSince = Date.now() - 6000; f.scanner.telemetry.lastVideoTime = f.scanner.video.currentTime;
    f.scanner.watchFrames();
    f.scanner.stopCamera('track_ended');
    f.scanner.destroy(); await settle();
    const sent = f.calls.filter(c => c.url === '/api/v1/scanner/events').map(c => JSON.parse(c.body));
    assert.equal(sent.length, 1);
    assert.deepEqual(sent[0].events.map(e => e.event), ['CAMERA_STARTED', 'CAMERA_NO_FRAMES', 'CAMERA_STOPPED']);
    assert.equal(sent[0].events[2].reason, 'track_ended');
    assert.match(sent[0].session, /^[0-9a-f-]{36}$/);
    assert.deepEqual(Object.keys(sent[0]).sort(), ['app_version', 'device_class', 'events', 'session']);
    f.w.close(); checks++;
  }
  // Nothing to send: no request.
  {
    const f = fixture(failed('x'));
    f.scanner.destroy(); await settle();
    assert.equal(f.calls.filter(c => c.url === '/api/v1/scanner/events').length, 0);
    f.w.close(); checks++;
  }
  console.log(`Scanner events and busy message (video review 4 Dec, item F): ${checks} scenarios passed.`);
})().catch(error => { console.error(error); process.exit(1); });
