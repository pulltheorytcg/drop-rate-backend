// Founders page: "Card language answers" (6 Dec 2026). Show cards lists the language report's
// for_the_owner rows; one tap answers one card, either a printing (language + provider + id) or a
// language alone, through the app's own authenticated client. Text is never HTML; only https
// pictures are shown; an answered card cannot be tapped again; a refusal is named and the card stays.
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const source = fs.readFileSync(path.join(__dirname, '../../backend/app/static/founder-dashboard.js'), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));

const ROWS = [
  {catalogue_id: 'c1', game: 'One Piece', name: '<b>Nami</b>', card_number: 'OP01-016', shopify_title: 'Nami OP01-016',
   shopify_image_url: 'https://cdn.example.test/nami.jpg', suggestion: {language: 'Japanese'},
   candidates_by_language: {
     English: [{provider: 'Punk Records', provider_id: 'OP01-016', language: 'English', set_name: 'Romance Dawn', rarity: 'R', image_url: 'javascript:alert(1)'}],
     Japanese: [{provider: 'Punk Records', provider_id: 'OP01-016', language: 'Japanese', set_name: 'ROMANCE DAWN', rarity: 'R', image_url: 'https://img.example.test/jp.png'}]}},
  {catalogue_id: 'c2', game: 'Pokemon', name: 'Eevee', card_number: '078/066', candidates_by_language: {}},
];

function fixture(answer) {
  const dom = new JSDOM(`<main>
    <section id="owner-view-settings"><button class="workspace-back">Back</button></section>
    <section id="owner-view-founders" class="hidden"><div class="business-heading"><h1>x</h1><p>y</p></div>
      <div id="business-content"></div></section></main>`, {url: 'https://example.test/owner#founders', runScripts: 'outside-only'});
  const w = dom.window, calls = [];
  w.DropRateWorkspace = {icon: () => w.document.createElement('span')};
  w.activateOwnerView = () => {};
  w.apiRequest = async (url, options = {}) => {
    calls.push({url, method: options.method || 'GET', body: options.body ? JSON.parse(options.body) : null});
    if (url.startsWith('/api/v1/catalogue-browser/coverage')) throw new Error('not in this test');
    return answer(url, options.body ? JSON.parse(options.body) : null);
  };
  w.eval(source);
  w.document.dispatchEvent(new w.CustomEvent('hub:founder-access', {detail: {allowed: true}}));
  const panel = w.document.querySelector('[aria-label="Card language answers"]');
  return {dom, w, calls, panel, show: panel.querySelector('button'), status: panel.querySelector('[role="status"]')};
}

(async () => {
  const f = fixture((url, body) => {
    if (url.endsWith('/language-report')) return {mode: 'REPORT_ONLY', for_the_owner: ROWS, rows: ROWS};
    if (body.catalogue_id === 'c1') return {status: 'LANGUAGE_SET_AND_LINKED', language: body.language};
    return {status: 'SKIPPED', reason: 'LANGUAGE_SET_MEANWHILE'};
  });
  assert.equal(f.calls.filter(c => c.url.includes('library-links')).length, 0, 'nothing loads until asked');
  f.show.click(); await tick(); await tick();
  assert.deepEqual([f.calls.at(-1).url, f.calls.at(-1).method], ['/api/v1/founder/catalogue/library-links/language-report', 'GET']);
  assert.match(f.status.textContent, /^2 card\(s\) to answer\. Nothing has changed yet\./);
  const cards = f.panel.querySelectorAll('.founder-language-card');
  assert.equal(cards.length, 2);
  assert.equal(cards[0].querySelector('strong').textContent, '<b>Nami</b> · OP01-016');
  assert.equal(f.panel.querySelector('.founder-language-card b'), null, 'names are text, never HTML');
  const pictures = [...cards[0].querySelectorAll('img')].map(img => img.src);
  assert.deepEqual(pictures, ['https://cdn.example.test/nami.jpg', 'https://img.example.test/jp.png'], 'only https pictures');
  const choices = [...cards[0].querySelectorAll('.founder-language-choice')];
  assert.deepEqual(choices.map(b => b.querySelector('.founder-language-label').textContent),
    ['English · Romance Dawn · R', 'Japanese · ROMANCE DAWN · R']);
  assert.ok(choices[1].classList.contains('suggested') && !choices[0].classList.contains('suggested'));
  assert.match(choices[1].textContent, /from the shop title, unconfirmed/);

  choices[1].click(); await tick(); await tick();
  const sent = f.calls.at(-1);
  assert.deepEqual([sent.url, sent.method], ['/api/v1/founder/catalogue/library-links/language-answer', 'POST']);
  assert.deepEqual(sent.body, {catalogue_id: 'c1', language: 'Japanese', provider: 'Punk Records', provider_id: 'OP01-016'});
  assert.equal(cards[0].querySelector('.founder-language-result').textContent, 'Saved: Japanese · ROMANCE DAWN · R');
  assert.ok([...cards[0].querySelectorAll('button')].every(b => b.disabled), 'an answered card cannot be tapped again');
  assert.match(f.status.textContent, /^1 card\(s\) left to answer\./);

  const only = [...cards[1].querySelectorAll('button')];
  assert.deepEqual(only.map(b => b.textContent), ['English', 'Japanese', 'Chinese', 'Korean']);
  only[0].click(); await tick(); await tick();
  assert.deepEqual(f.calls.at(-1).body, {catalogue_id: 'c2', language: 'English'});
  assert.equal(cards[1].querySelector('.founder-language-result').textContent, 'Not saved: already answered.');
  assert.ok(only.every(b => !b.disabled), 'a refused card can be answered again');
  assert.equal(f.calls.filter(c => c.method === 'POST').length, 2);
  assert.doesNotMatch(source.slice(source.indexOf('Card language answers')), /innerHTML/);
  f.dom.window.close();

  // Second section: printing questions for cards with a language.
  const g = fixture((url, body) => {
    if (url.endsWith('/printing-report')) return {mode: 'REPORT_ONLY', no_library_printing: 27,
      missing: [{catalogue_id: 'm1', game: 'One Piece', language: 'English', name: '<i>Luffy</i>', card_number: 'P', set_name: 'Promotion Cards'}],
      rows: [
      {catalogue_id: 'p1', game: 'One Piece', language: 'English', name: 'Basil Hawkins', card_number: 'OP07-029',
       candidates: [
         {provider: 'Punk Records', provider_id: 'OP07-029', name: 'Basil Hawkins', card_number: 'OP07-029', set_name: 'OP-07', rarity: 'SR', exact_match: true},
         {provider: 'Punk Records', provider_id: 'OP07-029_p1', name: 'Basil Hawkins', card_number: 'OP07-029', set_name: 'OP-07', rarity: 'SR', exact_match: false}]},
      {catalogue_id: 'd1', game: 'One Piece', language: 'English', name: 'DON!! Card (Egghead)', card_number: null,
       candidates: [{provider: 'CardTrader', provider_id: '900', language: 'Unknown', name: 'DON!! (Egghead)', card_number: '', set_name: 'OP-14', rarity: 'DON!!', exact_match: false, by_name: true}]}]};
    return {status: 'LINKED'};
  });
  const printPanel = g.panel;
  const loadPrint = [...printPanel.querySelectorAll('button')].find(b => b.textContent === 'Show printing questions');
  loadPrint.click(); await tick(); await tick();
  assert.equal(g.calls.at(-1).url, '/api/v1/founder/catalogue/library-links/printing-report');
  const statuses = [...printPanel.querySelectorAll('[role="status"]')].map(s => s.textContent);
  assert.match(statuses[1], /^2 card\(s\) to pick\. 27 more have no library printing at their number yet\. Nothing has changed\./);
  const picks = [...printPanel.querySelectorAll('.founder-language-card .founder-language-choice')];
  assert.equal(picks.length, 3);
  assert.match(picks[2].textContent, /DON!! \(Egghead\) · OP-14 · DON!! \(matched by name: this card has no number\)/);
  assert.ok(picks[0].classList.contains('suggested') && !picks[1].classList.contains('suggested'));
  const missingItems = [...printPanel.querySelectorAll('.founder-language-missing li')].map(li => li.textContent);
  assert.deepEqual(missingItems, ['<i>Luffy</i> · number P · Promotion Cards · English · One Piece']);
  assert.equal(printPanel.querySelector('.founder-language-missing i'), null, 'text, never HTML');
  picks[1].click(); await tick(); await tick();
  assert.deepEqual([g.calls.at(-1).url, g.calls.at(-1).method], ['/api/v1/founder/catalogue/library-links/printing-answer', 'POST']);
  assert.deepEqual(g.calls.at(-1).body, {catalogue_id: 'p1', provider: 'Punk Records', provider_id: 'OP07-029_p1'});
  assert.ok(picks.slice(0, 2).every(b => b.disabled), 'a picked card cannot be tapped again');
  assert.equal(picks[2].disabled, false, 'other cards stay tappable');
  assert.match(printPanel.querySelector('.founder-language-card .founder-language-result').textContent, /^Saved: Basil Hawkins · OP07-029 · OP-07 · SR$/);
  g.dom.window.close();
  console.log('PASS founder language answers: list on request, one tap per card, printing or language only, printing questions, text-only, https pictures');
})().catch(error => { console.error(error); process.exit(1); });
