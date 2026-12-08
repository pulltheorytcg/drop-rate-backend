// Founders: printing label review (8 Dec 2026). About 50 sample groups, one at a time, with the labels
// worked out on read; one tap per group stores a verdict; results show the error rate per class.
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const source = fs.readFileSync(path.join(__dirname, '../../backend/app/static/founder-scan-bench.js'), 'utf8');
const tick = async (n = 4) => { for (let i = 0; i < n; i++) await new Promise(resolve => setTimeout(resolve, 3)); };

(async () => {
  const dom = new JSDOM(`<head></head><body><div id="business-content"><section class="founder-control-groups"></section></div></body>`,
    {url: 'https://example.test/owner#founders', runScripts: 'outside-only', pretendToBeVisual: true});
  const w = dom.window, calls = [];
  w.eval(`var state = {session: {access_token: "t"}}; var apiRequest = async (url, options = {}) => window.__api(url, options);`);
  const groups = [
    {provider: 'Punk Records', system_code: 'ONE_PIECE_CARD_GAME', language: 'English', number_key: 'OP:5:67',
     sample_class: 'SAME_ART', printings: [
       {provider_id: 'OP05-067', set_name: 'OP-05', rarity: 'R', image_url: 'https://img.example/a.png', label: 'Base <b>x</b>',
        class: 'TEXT', evidence: ['set: OP-05', 'no variant suffix']},
       {provider_id: 'OP05-067_p2', set_name: 'Promotion card', rarity: 'R', image_url: 'http://img.example/b.png',
        label: 'Same art, different release', class: 'SAME_ART', evidence: ['same set, rarity and picture as OP05-067_p5']}]},
  ];
  let done = 0;
  w.__api = async (url, options) => {
    const body = options && options.body ? JSON.parse(options.body) : null;
    calls.push([url, body]);
    if (url === '/api/v1/founder/scan-bench/label-review' && !body)
      return {group: groups[done] || null, done, left: groups.length - done, sample_size: groups.length};
    if (url === '/api/v1/founder/scan-bench/label-review') { done += 1; return {review_id: 'r1'}; }
    if (url === '/api/v1/founder/scan-bench/label-review/results')
      return {by_class: {ALL: {RIGHT: 9, WRONG: 1, CANT_TELL: 0, error_rate: 0.1},
        TEXT: {error_rate: 0}, PICTURE: {error_rate: 0.2}, SAME_ART: {error_rate: null}, UNCLEAR: {error_rate: null}}};
    throw new Error(`unexpected ${url}`);
  };
  w.eval(source);
  const doc = w.document;
  doc.dispatchEvent(new w.CustomEvent('hub:founder-access', {detail: {allowed: true}}));
  const panel = doc.querySelector('[aria-label="Scan bench labelling"]');
  [...panel.querySelectorAll('button')].find(b => b.textContent === 'Review printing labels').click();
  await tick(6);
  const review = doc.querySelector('[aria-label="Printing label review"]');
  assert.ok(review && !review.hidden);
  assert.ok(review.textContent.includes('0 done · 1 left'));
  const labels = [...review.querySelectorAll('.dr-bench-label')].map(e => e.textContent);
  assert.deepEqual(labels, ['Base <b>x</b>', 'Same art, different release'], 'labels are text, never HTML');
  assert.equal(review.querySelectorAll('img').length, 1, 'https pictures only');
  assert.ok(review.textContent.includes('same set, rarity and picture as OP05-067_p5'), 'evidence is shown');
  review.querySelector('.dr-bench-review-note').value = 'the promo label is fine';
  [...review.querySelectorAll('button')].find(b => b.textContent === 'A label is wrong').click();
  await tick(6);
  const saved = JSON.parse(JSON.stringify(calls.find(c => c[1])[1]));
  assert.deepEqual(saved, {provider: 'Punk Records', system_code: 'ONE_PIECE_CARD_GAME', language: 'English',
    number_key: 'OP:5:67', sample_class: 'SAME_ART', verdict: 'WRONG', note: 'the promo label is fine'});
  assert.ok(!('labels_shown' in saved), 'the labels shown are recomputed on the server');
  assert.ok(review.textContent.includes('All sample groups reviewed'));
  [...panel.querySelectorAll('button')].find(b => b.textContent === 'Label review results').click();
  await tick(4);
  assert.match(panel.textContent, /error rate 10% \(text 0%, picture 20%, same art –, unclear –\)/);
  w.dispatchEvent(new w.Event('hub-session-cleared'));
  assert.ok(review.hidden && panel.hidden);
  console.log('founder-label-review: ok');
})().catch(error => { console.error(error); process.exit(1); });
