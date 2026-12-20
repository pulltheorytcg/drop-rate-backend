/* Phone test 7 Dec 2026 (video review): result sheets showed library ids ("428023:BT23-048.png",
   "583901:FP-045", "OP12-118_p2") as the version and said "1 matches". The number warnings on Vegeta and
   Tien stay: the reader read another card's number. The real scanner runs in jsdom. */
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const base = path.join(__dirname, '../../backend/app/static');
const source = fs.readFileSync(path.join(base, 'scanner-flow.js'), 'utf8');
const priceSource = fs.readFileSync(path.join(base, 'reference-value-display.js'), 'utf8');
const displaySource = fs.readFileSync(path.join(base, 'display-names.js'), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));
async function settle() { for (let i = 0; i < 12; i++) await tick(); }
let checks = 0;

async function scanWith(w, observation, snapshot) {
  const scan = {run: {id: 'run-1', decision: 'NEEDS_REVIEW', top_catalogue_id: 'c-1', risk_flags: [],
    ai_observation: {object_type: 'CARD', game: 'Dragon Ball', language: 'English', ...observation}},
    candidates: [{id: 'c1', catalogue_id: 'c-1', rank: 1, score: 0.9, source_kind: 'CATALOGUE',
      candidate_snapshot: {game: 'Dragon Ball Super Fusion World', language: 'English', product_type: 'CARD', ...snapshot}}]};
  const scanner = new w.DropRateScanner.Scanner({role: 'seller', session: () => ({access_token: 't', user: {id: 'a'}}),
    request: async url => url.endsWith('/resolve') ? scan : {}, afterSave: async () => {}, viewInventory: () => {}});
  await scanner.recognise('data:image/jpeg;base64,AA==');
  return scanner;
}

(async () => {
  const dom = new JSDOM('<button id="launch">Scan</button>', {url: 'https://example.test', runScripts: 'outside-only', pretendToBeVisual: true});
  const w = dom.window;
  w.HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  w.HTMLDialogElement.prototype.close = function () { this.open = false; };
  w.HTMLMediaElement.prototype.play = async () => {};
  w.URL.createObjectURL = () => 'blob:preview'; w.URL.revokeObjectURL = () => {};
  w.fetch = async () => ({ok: false});
  w.eval(displaySource); w.eval(priceSource); w.eval(source);

  assert.equal(w.DropRateDisplay.printingLabel('OP12-118_p2'), 'Parallel 2');
  assert.equal(w.DropRateDisplay.printingLabel('OP06-007_p1'), 'Parallel');
  assert.equal(w.DropRateDisplay.printingLabel('OP02-121_r1'), 'Reprint');
  assert.equal(w.DropRateDisplay.printingLabel('Foil'), ''); checks += 1;

  // Tien FP-045, read "FP-046": no id on the sheet.
  const tien = await scanWith(w, {name_english_guess: 'Tien Shinhan', card_number: 'FP-046', card_number_confidence: 0.63},
    {name: 'Tien Shinhan', card_number: 'FP-045', variant: '583901:FP-045', set_name: 'Promotion Card'});
  tien.showReview(); await settle();
  tien.openDetails(tien.items[0]); await settle();
  const sheet = tien.details.textContent + tien.dialog.textContent;
  assert.doesNotMatch(sheet, /583901/, 'no library id'); checks += 1;
  // The warning stays: FP-046 is another card's number (Nappa); the cure is a better read, not silence.
  assert.match(sheet, /is not the number read from your card \(FP-046\)/); checks += 1;
  tien.destroy();

  // Kaido P-040 read, ST04-003 offered: a different number is still a doubt. 20 Dec 2026: the reader rated that
  // read 0.4 (a guess), so the doubt asks the seller to check the number and no longer states the read as fact.
  const kaido = await scanWith(w, {name_english_guess: 'Kaido', card_number: 'P-040', card_number_confidence: 0.4},
    {name: 'Kaido', card_number: 'ST04-003', variant: 'Foil', set_name: 'Starter Deck'});
  kaido.showReview(); await settle(); kaido.openDetails(kaido.items[0]); await settle();
  assert.match(kaido.details.textContent, /Check this one: the number on your card was hard to read, so check it says ST04-003/); checks += 1;
  kaido.destroy();

  // A near miss whose name was NOT read the same (Mega Zygarde JP printing) still warns.
  const zygarde = await scanWith(w, {name_english_guess: 'Mega Zygarde ex', card_number: '044/080', card_number_confidence: 0.62},
    {name: 'メガジガルデex', card_number: '097/80', variant: 'M3-097', set_name: 'M3', language: 'Japanese', game: 'Pokemon'});
  zygarde.showReview(); await settle(); zygarde.openDetails(zygarde.items[0]); await settle();
  assert.match(zygarde.details.textContent, /is not the number read from your card \(044\/080\)/); checks += 1;
  assert.doesNotMatch(zygarde.details.textContent, /M3-097 ·|Variant.*M3-097/, 'no library id as the version'); checks += 1;
  zygarde.destroy();

  // One Piece _p2 reads as "Parallel 2", never the id.
  const bonney = await scanWith(w, {name_english_guess: 'Jewelry Bonney', card_number: 'OP12-118', game: 'One Piece'},
    {name: 'Jewelry Bonney', card_number: 'OP12-118', variant: 'OP12-118_p2', set_name: 'Legacy of the Master', game: 'One Piece'});
  bonney.showReview(); await settle(); bonney.openDetails(bonney.items[0]); await settle();
  assert.doesNotMatch(bonney.details.textContent + bonney.dialog.textContent, /OP12-118_p2/); checks += 1;
  bonney.destroy();

  assert.match(source, /count \+ \(count === 1 \? " match" : " matches"\)/);
  assert.match(source, /looksLikeNumber\(query\) \? SEARCH_STILL_NUMBER : SEARCH_STILL/); checks += 1;
  w.close();
  console.log(`Scan sheet human labels (7 Dec): ${checks} label, warning and wording checks passed.`);
})().catch(error => { console.error(error); process.exit(1); });
