/* 9 Dec 2026: a pane check (a stock or shop picture sent through the scanner to test it) tags its photo, so no
   benchmark, replay or labelling queue takes it for a phone photo. The real scanner runs in jsdom; only the network
   is fake: the request body the scanner sends is checked. */
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const base = path.join(__dirname, '../../backend/app/static');
const source = fs.readFileSync(path.join(base, 'scanner-flow.js'), 'utf8');
const priceSource = fs.readFileSync(path.join(base, 'reference-value-display.js'), 'utf8');

function fixture() {
  const dom = new JSDOM('<button id="launch">Scan</button>', {url: 'https://example.test', runScripts: 'outside-only', pretendToBeVisual: true});
  const w = dom.window;
  w.HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  w.HTMLDialogElement.prototype.close = function () { this.open = false; };
  w.HTMLMediaElement.prototype.play = async () => {};
  w.URL.createObjectURL = () => 'blob:preview'; w.URL.revokeObjectURL = () => {};
  w.fetch = async () => ({ok: false});
  w.eval(priceSource); w.eval(source);
  const bodies = [];
  const scanner = new w.DropRateScanner.Scanner({role: 'seller',
    session: () => ({access_token: 'test-token', user: {id: 'account-a'}}),
    request: async (url, options = {}) => {
      if (url.endsWith('/resolve')) { bodies.push(JSON.parse(options.body)); return {run: {id: 'run-1', decision: 'NEEDS_REVIEW'}, candidates: []}; }
      return {};
    },
    afterSave: async () => {}, viewInventory: () => {}});
  return {scanner, bodies, finish: () => { scanner.destroy(); w.close(); }};
}

(async () => {
  {
    const f = fixture();
    await f.scanner.recognise('data:image/jpeg;base64,AA==', null, {testUpload: true});
    assert.equal(f.bodies.length, 1);
    assert.deepEqual(f.bodies[0].capture_quality, {checks_version: 'pane-check', test_upload: true});
    f.finish();
  }
  {
    const f = fixture();
    await f.scanner.recognise('data:image/jpeg;base64,AB==', null, {testUpload: true, captureQuality: {checks_version: 'c7', used_anyway: true}});
    assert.deepEqual(f.bodies[0].capture_quality, {checks_version: 'c7', used_anyway: true, test_upload: true}, 'the photo checks are kept');
    f.finish();
  }
  {
    const f = fixture();
    await f.scanner.recognise('data:image/jpeg;base64,AC==');
    assert.equal(f.bodies[0].capture_quality, undefined, 'a real scan is never tagged');
    f.finish();
  }
  console.log('Pane check tag: 3 tagged, tagged-with-checks and untagged scans passed.');
})().catch(error => { console.error(error); process.exit(1); });
