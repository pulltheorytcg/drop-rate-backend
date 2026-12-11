// Founders: scan bench labelling page, mobile redesign (9 Dec 2026). Founder only, blind, one tap per photo.
// Step A "Which card is it?" only when the candidates are different cards; step B "Which version?" only when that
// card has more than one printing, with the differing words marked. Choosing is always a button (a picture opens
// the compare view). The bar never holds more than three buttons. A tap saves in the background, shows "Saved"
// with Undo, and moves on; Back/Undo withdraws the last label on the server at once (the next answer replaces the
// withdrawal); search holds "Not in our catalogue".
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const source = fs.readFileSync(path.join(__dirname, '../../backend/app/static/founder-scan-bench.js'), 'utf8');
const tick = async (n = 4) => { for (let i = 0; i < n; i++) await new Promise(resolve => setTimeout(resolve, 3)); };

(async () => {
  const dom = new JSDOM(`<head></head><body><div id="business-content"><section class="founder-control-groups"></section></div></body>`,
    {url: 'https://example.test/owner#founders', runScripts: 'outside-only', pretendToBeVisual: true});
  const w = dom.window;
  const calls = [], fetches = [];
  let labelGate = null, failNextLabel = 0, labelCount = 0;
  w.eval(`var state = {session: {access_token: "founder-token"}};
          var apiRequest = async (url, options = {}) => window.__api(url, options);`);
  const fastTimeout = w.setTimeout.bind(w);
  w.setTimeout = (fn, ms) => fastTimeout(fn, ms >= 1000 && ms < 5000 ? 0 : ms);   // retry waits only; Undo keeps its 10 s
  w.URL.createObjectURL = () => `blob:x${fetches.length}`;
  w.URL.revokeObjectURL = () => {};
  w.fetch = async (url, options) => { fetches.push([url, options]); return {ok: true, blob: async () => new w.Blob(['x'])}; };
  const P = (id, set_code, set_name, extra = {}) => ({candidate_id: id, set_code, set_name, version: null, language: 'English',
    finish: null, image_url: `/api/v1/founder/scan-bench/candidate-image/rX/${id}`, ...extra});
  const item = (id, cards, reason = 'UNLABELLED') => ({run_id: id, queue_reason: reason,
    photo_url: `/api/v1/founder/scan-bench/photo/${id}`, cards});
  const queue = [
    // two different cards: step A, then B for the card with three printings
    item('r1', [
      {game: 'One Piece', card_number: 'OP05-067', name: 'Usopp <b>x</b>', printings: [
        P('u1', 'OP05', 'Awakening of the New Era', {printing_label: 'Base'}),
        P('u2', 'OP05', 'Awakening of the New Era', {printing_label: 'Parallel (alt art)'}),
        P('u3', 'ST18', 'Starter Deck 18', {printing_label: 'Reprint – Starter Deck 18', language: 'Japanese'})]},
      {game: 'One Piece', card_number: 'OP05-068', name: 'Nami', printings: [P('n1', 'OP05', 'Awakening of the New Era')]}]),
    // one card, one printing: both steps skipped, one "This one" tile
    item('r2', [{game: 'Pokemon', card_number: '006/165', name: 'Charizard ex', printings: [P('c1', 'MEW', '151')]}]),
    // no candidates
    item('r3', [], 'RANK_BUG_8DEC'),
    // one card, two printings: straight to step B
    item('r4', [{game: 'One Piece', card_number: 'OP01-024', name: 'Luffy', printings: [
      P('l1', 'OP01', 'Romance Dawn'), P('l2', 'P', 'Promotion card', {printing_label: 'Promo – Promotion card (stamp not known)'})]}]),
  ];
  w.__api = async (url, options) => {
    const body = options && options.body ? JSON.parse(options.body) : null;
    calls.push([url, body]);
    if (url.startsWith('/api/v1/founder/scan-bench/queue?')) {
      const skip = decodeURIComponent(url.split('skip=')[1] || '').split(',');
      const open = queue.filter(q => !skip.includes(q.run_id));
      return {items: open.slice(0, 3), remaining: open.length, remaining_by_group: {UNLABELLED: 3, RANK_BUG_8DEC: 1},
              done: 11, labelled: {}, disputed: 0, blind: true};
    }
    if (url === '/api/v1/founder/scan-bench/label') {
      if (failNextLabel > 0) { failNextLabel -= 1; throw new Error('network down'); }
      if (labelGate) await labelGate.promise;
      labelCount += 1;
      return {label_id: `L${labelCount}`};
    }
    if (url === '/api/v1/founder/scan-bench/withdraw') return {label_id: `W${calls.filter(c => c[0].endsWith('/withdraw')).length}`, withdrawn_level: 'PRINTING'};
    if (url.startsWith('/api/v1/catalogue/search')) {
      return url.includes('zzz') ? {items: []} : {items: [{id: 'cat1', card_number: 'OP01-024', name: 'Luffy', set_name: 'Promo', language: 'English'}]};
    }
    throw new Error(`unexpected ${url}`);
  };
  const gate = () => { let release; const promise = new Promise(r => { release = r; }); return {promise, release}; };
  w.eval(source);
  const doc = w.document;
  assert.equal(doc.querySelector('[aria-label="Scan bench labelling"]'), null, 'nothing before founder access');
  doc.dispatchEvent(new w.CustomEvent('hub:founder-access', {detail: {allowed: true}}));
  const panel = doc.querySelector('[aria-label="Scan bench labelling"]');
  assert.ok(panel && !panel.hidden);
  assert.ok(panel.textContent.includes('Help train the scanner: we show you a photo you scanned, you tap the card it really is.'));
  assert.equal(calls.length, 0, 'loads only on request');
  const bench = doc.querySelector('.dr-bench[aria-label="Scan bench"]');
  const barButtons = () => [...bench.querySelectorAll('.dr-bench-bar button')].filter(b => !b.hidden && !b.closest('.dr-bench-compare'))
    .map(b => b.textContent);
  const byLabel = name => bench.querySelector(`.dr-bench-top [aria-label="${name}"]`);
  const labels = () => calls.filter(c => c[0] === '/api/v1/founder/scan-bench/label').map(c => JSON.parse(JSON.stringify(c[1])));

  [...panel.querySelectorAll('button')].find(b => b.textContent === 'Open scan bench').click();
  await tick(8);
  assert.ok(!bench.hidden && doc.body.classList.contains('dr-bench-open'));
  // Header: what is left, in words ("N to settle · M new", Sunny 11 Dec), a progress bar (11 done of 15), icons with
  // labels; the breakdown behind Info.
  const words = bench.querySelector('.dr-bench-progress').textContent.match(/^(\d+) to settle · (\d+) new$/);
  assert.ok(words, bench.querySelector('.dr-bench-progress').textContent);
  const meter = bench.querySelector('progress.dr-bench-meter');
  assert.equal(meter.value, 11);
  assert.equal(Number(words[1]) + Number(words[2]), meter.max - meter.value, 'the words add up to what is left');
  const leftInWords = () => {
    const m = bench.querySelector('.dr-bench-progress').textContent.match(/^(\d+) to settle · (\d+) new$/);
    return m ? Number(m[1]) + Number(m[2]) : null;
  };
  for (const name of ['Info', 'Back', 'Skip', 'Close']) assert.ok(byLabel(name), name);
  const info = bench.querySelector('.dr-bench-info');
  assert.ok(info.hidden);
  byLabel('Info').click();
  assert.ok(!info.hidden && /Never-labelled scans come first/.test(info.textContent));
  byLabel('Info').click();
  // The photo, fetched with the founder's sign-in, and the two close-up slots.
  assert.deepEqual(JSON.parse(JSON.stringify(fetches[0])), ['/api/v1/founder/scan-bench/photo/r1',
    {headers: {Authorization: 'Bearer founder-token'}, cache: 'no-store'}]);
  assert.match(bench.querySelector('.dr-bench-photo').getAttribute('src'), /^blob:/);
  assert.equal(bench.querySelectorAll('.dr-bench-crop').length, 2);
  // Step A: one row per distinct card, name large, number, no engine order or score; nothing pre-selected.
  assert.equal(bench.querySelector('.dr-bench-step-title').textContent, 'Which card is it?');
  const rows = [...bench.querySelectorAll('.dr-bench-card-row')];
  assert.deepEqual(rows.map(r => r.querySelector('.dr-bench-card-name').textContent), ['Usopp <b>x</b>', 'Nami'], 'text, never HTML');
  assert.equal(bench.querySelector('.dr-bench-card-row b'), null);
  assert.ok(!/rank|score|top pick|suggest/i.test(bench.textContent));
  assert.equal(bench.querySelector('[aria-pressed="true"], .selected, :checked'), null);
  assert.deepEqual(barButtons(), ['None of these', "Can't tell from this photo"], 'step A: two buttons, no "not sure which version"');
  assert.equal(doc.querySelectorAll('style, [style]').length, 0, 'no style element or attribute (the CSP blocks them)');
  // Pictures through our own image route with the founder's sign-in.
  await tick(4);
  assert.ok(fetches.some(f => f[0] === '/api/v1/founder/scan-bench/candidate-image/rX/u1'));

  // Step A: tapping a picture opens the compare view and never labels (a one-version card included).
  const compareView = bench.querySelector('.dr-bench-compare');
  rows[1].querySelector('.dr-bench-card-pic').click();
  assert.ok(!compareView.hidden, 'step A picture opens the compare view');
  assert.ok(compareView.textContent.includes('This version'));
  assert.equal(labels().length, 0, 'a step A picture tap does not label');
  [...compareView.querySelectorAll('button')].find(b => b.textContent === 'Back').click();
  assert.ok(compareView.hidden);
  rows[0].querySelector('.dr-bench-card-pic').click();
  assert.ok(!compareView.hidden && compareView.textContent.includes('This card'));
  assert.equal(labels().length, 0);
  // "This one" on a card with several versions goes on to step B; still nothing labelled.
  [...compareView.querySelectorAll('button')].find(b => b.textContent === 'This one').click();
  assert.ok(compareView.hidden);
  assert.equal(labels().length, 0);
  assert.equal(bench.querySelector('.dr-bench-step-title').textContent, 'Which version?');
  [...bench.querySelectorAll('.dr-bench-link')].find(b => b.textContent.includes('Other card')).click();
  assert.equal(bench.querySelector('.dr-bench-step-title').textContent, 'Which card is it?');

  // Step B for Usopp: three versions; only the differing facts are marked.
  [...bench.querySelectorAll('.dr-bench-card-row')][0].querySelector('.dr-bench-card-choose').click();
  assert.equal(bench.querySelector('.dr-bench-step-title').textContent, 'Which version?');
  assert.deepEqual(barButtons(), ['None of these', 'Right card, not sure which version', "Can't tell from this photo"]);
  const tiles = [...bench.querySelectorAll('.dr-bench-version')];
  assert.equal(tiles.length, 3);
  assert.deepEqual([...tiles[2].querySelectorAll('.dr-bench-fact')].map(f => f.textContent),
    ['Reprint', 'ST18 · Starter Deck 18', 'Japanese'], 'no finish line when the finish is not known');
  assert.deepEqual([...tiles[2].querySelectorAll('mark.dr-bench-differs')].map(m => m.textContent),
    ['Reprint', 'ST18 · Starter Deck 18', 'Japanese'], 'version, set and language differ; finish does not');
  // Tapping a picture opens the compare view; it never labels.
  tiles[1].querySelector('.dr-bench-version-pic').click();
  assert.ok(!compareView.hidden);
  assert.equal(labels().length, 0, 'a picture tap does not label');
  [...compareView.querySelectorAll('button')].find(b => b.textContent === 'Back').click();
  assert.ok(compareView.hidden);
  // "This one" in the compare view labels that printing; the next photo shows at once with "Saved" and Undo.
  tiles[1].querySelector('.dr-bench-version-pic').click();
  labelGate = gate();
  [...compareView.querySelectorAll('button')].find(b => b.textContent === 'This one').click();
  await tick(2);
  assert.ok(compareView.hidden);
  assert.ok(bench.textContent.includes('Charizard ex'), 'next photo shown while saving');
  const toast = bench.querySelector('.dr-bench-toast');
  assert.ok(!toast.hidden && toast.textContent.includes('Saved') && toast.textContent.includes('Undo'));
  assert.deepEqual([labels()[0].run_id, labels()[0].level, labels()[0].candidate_id, labels()[0].picked_from],
    ['r1', 'PRINTING', 'u2', 'CANDIDATES']);
  assert.deepEqual([meter.value, leftInWords()], [12, 3], 'progress moves on a label');
  labelGate.release(); labelGate = null; await tick(6);

  // r2: one card, one printing: no step A, a single tile with "This one".
  assert.equal(bench.querySelector('.dr-bench-step-title').textContent, 'Which version?');
  assert.equal(bench.querySelectorAll('.dr-bench-version').length, 1);
  assert.equal(bench.querySelectorAll('.dr-bench-body mark').length, 0, 'nothing to mark with one version');
  // Undo goes back to r1 and withdraws its label on the server at once (never edits it); the count goes back.
  [...toast.querySelectorAll('button')].find(b => b.textContent === 'Undo').click();
  await tick(4);
  assert.ok(toast.hidden);
  assert.equal(bench.querySelector('.dr-bench-step-title').textContent, 'Which card is it?', 'back on r1, from step A');
  const withdrawals = calls.filter(c => c[0] === '/api/v1/founder/scan-bench/withdraw').map(c => c[1]);
  assert.deepEqual(withdrawals, [{run_id: 'r1', label_id: 'L1'}], 'Undo withdraws at once, even if nothing else is chosen');
  assert.deepEqual([meter.value, leftInWords()], [11, 4], 'the count goes back on Undo');
  [...bench.querySelectorAll('.dr-bench-card-row')][1].querySelector('.dr-bench-card-choose').click();   // Nami: one printing
  await tick(6);
  assert.deepEqual([labels()[1].run_id, labels()[1].level, labels()[1].candidate_id, labels()[1].supersedes_label_id],
    ['r1', 'PRINTING', 'n1', 'W1'], 'the new answer replaces the withdrawal');
  assert.deepEqual([meter.value, leftInWords()], [12, 3]);

  // r2 again: "This one".
  assert.ok(bench.textContent.includes('Charizard ex'));
  bench.querySelector('.dr-bench-this').click();
  await tick(6);
  assert.deepEqual([labels()[2].run_id, labels()[2].candidate_id], ['r2', 'c1']);

  // r3: no candidates; a recheck says only that the earlier answer is hidden; a failed save is retried.
  assert.ok(bench.textContent.includes('No suggestions for this photo'));
  assert.ok(bench.textContent.includes('Recheck: the earlier answer is hidden'));
  failNextLabel = 1;
  [...bench.querySelectorAll('.dr-bench-bar button')].find(b => b.textContent === "Can't tell from this photo").click();
  await tick(12);
  const r3 = labels().filter(l => l.run_id === 'r3');
  assert.equal(r3.length, 2, 'retried after a failure');
  assert.equal(r3[1].level, 'CANT_TELL');

  // r4: one card, two printings: straight to step B; "not sure which version" is card level.
  assert.equal(bench.querySelector('.dr-bench-step-title').textContent, 'Which version?');
  [...bench.querySelectorAll('.dr-bench-bar button')].find(b => b.textContent === 'Right card, not sure which version').click();
  await tick(6);
  const r4 = labels().filter(l => l.run_id === 'r4').pop();
  assert.deepEqual([r4.level, r4.candidate_id], ['CARD', 'l1']);
  assert.ok(bench.textContent.includes('Nothing left to label'));
  const asked = calls.filter(c => c[0].startsWith('/api/v1/founder/scan-bench/queue?')).length;
  await tick(10);
  assert.equal(calls.filter(c => c[0].startsWith('/api/v1/founder/scan-bench/queue?')).length, asked, 'an empty queue is asked once');

  // Search: "Not in our catalogue" lives in the search when nothing matches; results choose version or card.
  byLabel('Close').click();
  assert.ok(bench.hidden && !doc.body.classList.contains('dr-bench-open'));
  queue.push(item('r5', [{game: 'One Piece', card_number: 'OP09-001', name: 'Shanks', printings: [P('s1', 'OP09', 'Emperors')]}]));
  [...panel.querySelectorAll('button')].find(b => b.textContent === 'Open scan bench').click();
  await tick(8);
  assert.ok(bench.textContent.includes('Shanks'));
  [...bench.querySelectorAll('.dr-bench-bar button')].find(b => b.textContent === 'None of these').click();
  const sheet = bench.querySelector('.dr-bench-sheet');
  assert.ok(!sheet.hidden);
  const input = sheet.querySelector('input');
  const nic = sheet.querySelector('.dr-bench-nic');
  input.value = 'zzz'; input.dispatchEvent(new w.Event('input', {bubbles: true}));
  await tick(120);
  assert.ok(!nic.hidden && sheet.textContent.includes('Nothing matches.'));
  input.value = 'OP01-024'; input.dispatchEvent(new w.Event('input', {bubbles: true}));
  await tick(120);
  assert.ok(nic.hidden, '"Not in our catalogue" sits with the results only as their last row');
  [...sheet.querySelectorAll('button')].find(b => b.textContent === 'This card, version not sure').click();
  await tick(6);
  const r5 = labels().filter(l => l.run_id === 'r5').pop();
  assert.deepEqual([r5.level, r5.catalogue_id, r5.picked_from, r5.candidate_id], ['CARD', 'cat1', 'SEARCH', undefined]);
  assert.ok(sheet.hidden);

  // Every label records the control that made it (11 Dec 2026): never a picture.
  assert.deepEqual(labels().map(l => [l.run_id, l.level, l.picked_via]), [
    ['r1', 'PRINTING', 'COMPARE_BUTTON'],     // step B compare view, "This one"
    ['r1', 'PRINTING', 'ROW_BUTTON'],         // after Undo: Nami's choose button in step A
    ['r2', 'PRINTING', 'TILE_BUTTON'],        // the tile's "This one"
    ['r3', 'CANT_TELL', 'CANT_TELL_BUTTON'],  // failed once, retried
    ['r3', 'CANT_TELL', 'CANT_TELL_BUTTON'],
    ['r4', 'CARD', 'NOT_SURE_BUTTON'],
    ['r5', 'CARD', 'SEARCH_RESULT'],
  ]);
  // Signing out empties the bench.
  w.dispatchEvent(new w.Event('hub-session-cleared'));
  assert.ok(panel.hidden && bench.hidden);
  console.log('founder-scan-bench: ok');
})().catch(error => { console.error(error); process.exit(1); });
