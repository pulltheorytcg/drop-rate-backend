/* 12 Dec 2026 (owner's delegation, via the lead): an English card with no English picture anywhere may be shown with the
   Japanese printing's picture, which the server marks (X-Picture-Language: Japanese, behind its flag). The scanner labels
   it "Japanese version shown"; an ordinary picture is not labelled. The real scanner runs in jsdom; the network is fake. */
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const base = path.join(__dirname, '../../backend/app/static');
const source = fs.readFileSync(path.join(base, 'scanner-flow.js'), 'utf8');
const priceSource = fs.readFileSync(path.join(base, 'reference-value-display.js'), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));
async function settle() { for (let i = 0; i < 30; i++) await tick(); await new Promise(r => setTimeout(r, 10)); for (let i = 0; i < 30; i++) await tick(); }

const kaido = {id: 'c-kaido', catalogue_id: 'kaido', rank: 1, score: 1, source_kind: 'CATALOGUE',
  candidate_snapshot: {name: 'Kaido (Event Pack Vol. 9)', game: 'One Piece', language: 'English', card_number: 'P-040',
    set_name: 'Promotion card', variant: 'Foil', product_type: 'CARD'}};
const answer = {run: {id: 'run-1', decision: 'NEEDS_REVIEW', top_catalogue_id: 'kaido', risk_flags: [],
  ai_observation: {object_type: 'CARD', game: 'One Piece', language: 'English', name_guess: 'Kaido', card_number: 'P-040'}},
  candidates: [kaido]};

async function sheet(language) {
  const dom = new JSDOM('<button id="launch">Scan</button>', {url: 'https://example.test', runScripts: 'outside-only', pretendToBeVisual: true});
  const w = dom.window;
  w.HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  w.HTMLDialogElement.prototype.close = function () { this.open = false; };
  w.HTMLMediaElement.prototype.play = async () => {};
  w.URL.createObjectURL = () => 'blob:picture'; w.URL.revokeObjectURL = () => {};
  const asked = [];
  w.fetch = async url => { asked.push(String(url));
    if (!String(url).includes('/candidates/c-kaido/image')) return {ok: false, status: 404, headers: {get: () => null}};
    return {ok: true, status: 200, headers: {get: name => ({'content-type': 'image/png',
      'x-picture-language': language})[name.toLowerCase()] ?? null}, blob: async () => new w.Blob(['x'], {type: 'image/png'})}; };
  w.eval(priceSource); w.eval(source);
  const scanner = new w.DropRateScanner.Scanner({role: 'seller', session: () => ({access_token: 't', user: {id: 'a'}}),
    request: async url => (url.endsWith('/resolve') ? answer : {}), afterSave: async () => {}, viewInventory: () => {}});
  await scanner.recognise('data:image/jpeg;base64,AA=='); await settle();
  scanner.openDetails(scanner.items[0]); await settle();
  const out = {labels: [...scanner.details.querySelectorAll('[data-stand-in="japanese"]')].map(l => l.textContent),
    asked: asked.filter(u => u.includes('/image')).length};
  scanner.destroy(); w.close();
  return out;
}

(async () => {
  const marked = await sheet('Japanese');
  assert.ok(marked.asked >= 1, 'the picture came through our route');
  assert.ok(marked.labels.length >= 1 && marked.labels.every(t => t === 'Japanese version shown'), JSON.stringify(marked));
  const plain = await sheet(undefined);
  assert.equal(plain.labels.length, 0, 'an ordinary picture is not labelled');
  console.log('Japanese stand-in picture: labelled when the server marks it, never otherwise.');
})().catch(error => { console.error(error); process.exit(1); });
